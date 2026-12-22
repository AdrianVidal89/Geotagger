//! Revelado a medias para la GPU del navegador.
//!
//! El pipeline de LightCraft tiene dos partes: la que mira a los vecinos de
//! cada pixel (muestreo, balance, ruido, base de luces/sombras, bandas de
//! claridad y textura, neblina, mascaras) y el acabado, que es pixel a pixel.
//! La primera apenas cambia al mover un deslizador; la segunda cambia siempre
//! y en un solo hilo de WebAssembly cuesta ~100 ns por pixel (casi todo el
//! tiempo de cada fotograma).
//!
//! Aqui se prepara la primera, una sola vez, y se entrega como texturas en
//! coma flotante; el acabado lo hace `static/lightcraft/gl.js` con WebGL2: el
//! mismo calculo que `lightcraft_pipeline::finish`, traducido de
//! `crates/gpu/src/wgsl/finish.wgsl` de LightCraft (MIT/Apache-2.0). Los
//! parametros salen de `FinishParams` del propio motor, asi que la vista y la
//! foto guardada coinciden.

use std::sync::Arc;

use lightcraft_develop::{DevelopSettings, VignetteStyle, WbMode};
use lightcraft_pipeline::finish::{FinishParams, GRAIN_HASH, MASK_SUMS, MASK_TERMS, SRGB_LUT_N, mask_terms, srgb_lut};
use lightcraft_pipeline::{Quality, RenderRequest, SourceInfo, colorops, local, masks, tone};
use lightcraft_raster::blur::gaussian;
use lightcraft_raster::{Plane, Rgb32f};

/// Entradas de cada curva (`lightcraft_pipeline::finish` las hace asi).
const CURVE_N: usize = 1024;
/// Mascaras que admite el sombreador.
pub const MAX_MASKS: usize = 24;

/// Que ha cambiado desde el ultimo `frame` y hay que volver a subir.
pub const IMG: u32 = 1;
pub const PLANES: u32 = 2;
pub const MASKS: u32 = 4;
pub const CHROMA: u32 = 8;
/// La vista es una aproximacion (balance de blancos en vivo): pedir la exacta.
pub const APPROX: u32 = 16;
/// Quedan planos por adelantar.
pub const MORE: u32 = 32;

type M3 = [[f32; 3]; 3];
const ID: M3 = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]];

/// Campos del bloque de parametros: nombre y palabras de 32 bits.
const FIELDS: &[(&str, usize)] = &[
    ("W", 1), ("H", 1), ("NMASK", 1), ("MASK_OFF", 1), ("SRGB_OFF", 1), ("CURVE_OFF", 1), ("CURVES", 1),
    ("GAIN", 1), ("EV", 1), ("AIR", 1), ("AIR_PRE", 1), ("HL", 1), ("SH", 1), ("CLAR", 1), ("TEX", 1),
    ("DEHAZE", 1), ("SHARPEN", 1), ("SHARPEN_MASK", 1),
    ("HAS_BASE", 1), ("HAS_CLAR", 1), ("HAS_TEX", 1), ("HAS_DARK", 1), ("HAS_CHROMA", 1),
    ("OPS_IDENTITY", 1), ("VIBRANCE", 1), ("SATURATION", 1),
    ("MIXER", 1), ("MIX_HUE", 8), ("MIX_SAT", 8), ("MIX_LUM", 8),
    ("BW", 1), ("BW_MIX", 8), ("GRADING", 1), ("WHEELS", 12), ("BLENDING", 1), ("BALANCE", 1), ("SKIN", 1), ("BANDH", 8),
    ("VIG", 1), ("VIG_AMOUNT", 1), ("VIG_START", 1), ("VIG_WIDTH", 1), ("VIG_ASPECT_MIX", 1), ("VIG_POWER", 1),
    ("VIG_HL", 1), ("VIG_STYLE", 1),
    ("GRAIN", 1), ("GRAIN_AMT", 1), ("GRAIN_SC", 1), ("GRAIN_ROUGH", 1), ("GRAIN_SEED", 1), ("GRAIN_AFF", 6),
    ("REFINE_SAT", 1), ("CALIB", 1), ("CALIB_M", 9), ("SHADOW_TINT", 1), ("OUT_M", 9), ("OUT_Y", 3),
    // propios: balance en vivo (matriz sobre la imagen ya subida) y mascara en rojo
    ("WBD", 1), ("WBD_M", 9), ("OVER", 1), ("OVER_AMT", 1),
];

/// Constantes y campos para el sombreador, como `#define`.
pub fn glsl_header() -> String {
    let f = |v: f32| format!("{v:?}");
    let mut s = String::new();
    let mut d = |k: &str, v: String| s += &format!("#define {k} {v}\n");
    let mut i = 0;
    for (n, len) in FIELDS {
        d(&format!("F_{n}"), i.to_string());
        i += len;
    }
    d("P_VEC4", i.div_ceil(4).to_string());
    d("TONE_MIN_EV", f(tone::LUT_MIN_EV));
    d("TONE_MAX_EV", f(tone::LUT_MAX_EV));
    d("TONE_N", tone::LUT_N.to_string());
    d("CHROMA_N", tone::CHROMA_N.to_string());
    d("TONE_MIN_GAIN", f(2f32.powf(tone::LUT_MIN_EV)));
    d("SRGB_N", SRGB_LUT_N.to_string());
    d("CURVE_N", CURVE_N.to_string());
    d("MASK_TERMS", MASK_TERMS.to_string());
    d("MASK_SUMS", MASK_SUMS.to_string());
    d("SHADOW_TINT_K", f(colorops::SHADOW_TINT));
    for (k, h) in GRAIN_HASH.iter().enumerate() {
        d(&format!("GRAIN_H{k}"), format!("{h}u"));
    }
    let [to_lms, from_lms, to_lab, from_lab] = lightcraft_color::perceptual::oklab_matrices();
    for (n, m) in [("OK_TO_LMS", to_lms), ("OK_FROM_LMS", from_lms), ("OK_TO_LAB", to_lab), ("OK_FROM_LAB", from_lab)] {
        // GLSL guarda las matrices por columnas: se escriben traspuestas
        let v: Vec<String> = (0..3).flat_map(|c| (0..3).map(move |r| (r, c))).map(|(r, c)| f(m[r][c])).collect();
        d(n, format!("mat3({})", v.join(",")));
    }
    s
}

struct Block(Vec<u32>);
impl Block {
    fn new() -> Block {
        Block(vec![0; FIELDS.iter().map(|f| f.1).sum::<usize>().div_ceil(4) * 4])
    }
    fn at(name: &str) -> usize {
        let mut i = 0;
        for (n, len) in FIELDS {
            if *n == name {
                return i;
            }
            i += len;
        }
        unreachable!("campo {name}")
    }
    fn u(&mut self, name: &str, v: u32) {
        self.0[Self::at(name)] = v;
    }
    fn f(&mut self, name: &str, v: f32) {
        self.u(name, v.to_bits());
    }
    fn b(&mut self, name: &str, v: bool) {
        self.u(name, v as u32);
    }
    fn fs(&mut self, name: &str, v: &[f32]) {
        let i = Self::at(name);
        for (k, x) in v.iter().enumerate() {
            self.0[i + k] = x.to_bits();
        }
    }
}

type Slot = Option<(u32, Arc<Plane>)>;

/// Lo preparado para un encuadre: la imagen (con su balance, retoques y ruido)
/// y sus planos.
struct Prep {
    geo: u64,
    /// Todo lo que define la imagen salvo el balance de blancos, y con el.
    base_key: u64,
    lin_key: u64,
    wb: M3,
    w: usize,
    h: usize,
    sampled: Arc<Rgb32f>,
    img: Arc<Rgb32f>,
    log_l: Arc<Plane>,
    base: Slot,
    clar: Slot,
    tex: Slot,
    dark: Slot,
    air: f32,
    chroma: Option<(u32, Arc<Rgb32f>)>,
    alphas: Vec<(u64, Arc<Vec<u8>>)>,
    /// Lo que la GPU todavia no tiene
    dirty: u32,
}

/// Dos juegos: 0 la edicion, 1 el "antes" cuando no comparte imagen con ella.
#[derive(Default)]
pub struct Gpu {
    slots: [Option<Prep>; 2],
    pub slot: usize,
    pub w: usize,
    pub h: usize,
    pub params: Vec<u32>,
    pub aux: Vec<f32>,
    /// Orden de las capas de mascara de la ultima vista
    layers: Vec<Arc<Vec<u8>>>,
    layer_keys: Vec<u64>,
}

pub struct Ask {
    pub max_w: usize,
    pub max_h: usize,
    pub apply_crop: bool,
    /// Arrastrando: el balance de blancos se aplica en la GPU, sin rehacer nada
    pub live: bool,
    /// Adelantar un plano que los ajustes aun no piden
    pub warm: bool,
    pub before: bool,
    /// Mascara a pintar en rojo (-1: ninguna)
    pub overlay: i32,
}

fn hash_of(parts: impl std::hash::Hash) -> u64 {
    use std::hash::{BuildHasher, BuildHasherDefault, DefaultHasher};
    BuildHasherDefault::<DefaultHasher>::default().hash_one(parts)
}

/// Reutiliza el plano si se hizo con el mismo radio.
fn plane_at(slot: &mut Slot, sigma: f32, f: impl FnOnce() -> Plane) -> bool {
    if matches!(slot, Some((k, _)) if *k == sigma.to_bits()) {
        return false;
    }
    *slot = Some((sigma.to_bits(), Arc::new(f())));
    true
}

impl Gpu {
    pub fn clear(&mut self) {
        *self = Gpu::default();
    }

    /// Volver a subirlo todo (el navegador ha perdido el contexto de la GPU).
    pub fn resend(&mut self) {
        for p in self.slots.iter_mut().flatten() {
            p.dirty = IMG | PLANES | MASKS | if p.chroma.is_some() { CHROMA } else { 0 };
        }
        self.layer_keys.clear();
    }

    /// Prepara la vista de `s` (ya con las correcciones de fuerza). Devuelve
    /// que hay que subir, o `None` si estos ajustes no los sabe hacer la GPU.
    pub fn frame(&mut self, src: &Arc<Rgb32f>, info: &SourceInfo, s: &DevelopSettings, a: &Ask) -> Option<u32> {
        let mut req = RenderRequest::fit(a.max_w, a.max_h);
        req.quality = Quality::Full;
        req.apply_crop = a.apply_crop;
        let effective = s.effective();
        let rendition = lightcraft_pipeline::settings_for(&effective, &req);
        let plan = lightcraft_pipeline::plan(src, info, &rendition, &req);
        let s: &DevelopSettings = &plan.settings;
        let (w, h) = (plan.w, plan.h);
        // La misma vista sin su balance: si solo cambia el, la imagen vale
        let mut nowb = s.clone();
        nowb.wb.mode = WbMode::AsShot;
        let base_key = lightcraft_pipeline::plan(src, info, &nowb, &req).lin_key;
        let wb = local::wb_matrix_for(info, s).unwrap_or(ID);

        // El "antes" comparte la imagen de la edicion si solo hay ajustes de
        // acabado o balance: asi alternar es instantaneo
        let shares = matches!(&self.slots[0], Some(p) if p.base_key == base_key && p.geo == plan.geo);
        self.slot = if a.before && !shares { 1 } else { 0 };
        let slot = &mut self.slots[self.slot];
        let live = a.live || a.before;

        let fits = matches!(slot, Some(p) if p.geo == plan.geo && p.base_key == base_key && (live || p.lin_key == plan.lin_key));
        if !fits {
            let old = slot.take().filter(|p| p.geo == plan.geo);
            let sampled = old.map(|p| p.sampled).unwrap_or_else(|| Arc::new(plan.frame.sample(src, w, h)));
            let d = &s.detail;
            let untouched = wb == ID && plan.eyes.is_empty() && !lightcraft_pipeline::lin_needs_cpu(s, info) && d.nr_luminance <= 0.0 && d.nr_color <= 0.0;
            let img = if untouched {
                sampled.clone()
            } else {
                let mut img = (*sampled).clone();
                lightcraft_pipeline::lin_cpu(&mut img, info, &plan);
                local::denoise(&mut img, s, plan.src_long, plan.frame.output_long(w, h));
                Arc::new(img)
            };
            let log_l = Arc::new(img.map(local::log_lum));
            *slot = Some(Prep {
                geo: plan.geo, base_key, lin_key: plan.lin_key, wb, w, h, sampled, img, log_l,
                base: None, clar: None, tex: None, dark: None, air: 1.0, chroma: None, alphas: Vec::new(),
                dirty: IMG | PLANES | MASKS,
            });
        }
        let p = slot.as_mut()?;

        // Planos: los que piden los ajustes y, con tiempo libre, uno mas
        let sg = local::plane_sigmas(s, plan.px_per_long, Quality::Full);
        let mut every = s.clone();
        (every.light.highlights, every.effects.clarity, every.effects.texture, every.effects.dehaze) = (1.0, 1.0, 1.0, 1.0);
        let all = local::plane_sigmas(&every, plan.px_per_long, Quality::Full);
        let mut spare = a.warm;
        let mut more = false;
        let (img, log_l) = (p.img.clone(), p.log_l.clone());
        let mut fresh = false;
        let mut want = |slot: &mut Slot, need: Option<f32>, any: Option<f32>, f: &dyn Fn(f32) -> Plane| {
            let Some(sigma) = need.or(any) else { return false };
            let have = matches!(slot, Some((k, _)) if *k == sigma.to_bits());
            if have {
                return false;
            }
            if need.is_none() {
                if !spare {
                    more = true;
                    return false;
                }
                spare = false;
            }
            fresh = true;
            plane_at(slot, sigma, || f(sigma))
        };
        want(&mut p.base, sg.base, all.base, &|v| local::guided_fast(&log_l, v, local::BASE_EPS));
        want(&mut p.clar, sg.clarity, all.clarity, &|v| local::guided_fast(&log_l, v, local::CLARITY_EPS));
        want(&mut p.tex, sg.texture, all.texture, &|v| gaussian(&log_l, v));
        if want(&mut p.dark, sg.dark, all.dark, &|v| gaussian(&img.map(local::dark_of), v)) {
            p.air = p.dark.as_ref().map_or(1.0, |d| local::airlight(&d.1));
        }
        if fresh {
            p.dirty |= PLANES;
        }
        if let Some(v) = sg.chroma
            && !matches!(&p.chroma, Some((k, _)) if *k == v.to_bits())
        {
            p.chroma = Some((v.to_bits(), Arc::new(gaussian(&img.map(masks::chromaticity), v))));
            p.dirty |= CHROMA;
        }

        // Mascaras: cada una se evalua solo si cambia su forma
        let ev = s.light.exposure as f32;
        let mut terms: Vec<[f32; MASK_TERMS]> = Vec::new();
        let mut alphas: Vec<(u64, Arc<Vec<u8>>)> = Vec::new();
        let mut over = (0u32, 1.0f32);
        for m in &s.masks {
            let shown = a.overlay >= 0 && !a.before && m.id == a.overlay as u32;
            if m.components.is_empty() || !(m.visible || shown) {
                continue;
            }
            if alphas.len() == MAX_MASKS {
                return None;
            }
            // La cantidad (0..100) escala los terminos, no la mascara
            let mut shape = m.clone();
            shape.adjust = Default::default();
            shape.name = String::new();
            let amount = (m.adjust.amount / 100.0) as f32;
            let text = serde_json::to_string(&shape).unwrap_or_default();
            let uses_ev = text.contains("Range") || text.contains("sky") || plan.mattes.is_none();
            let key = hash_of((p.lin_key, text, uses_ev.then(|| ev.to_bits()), plan.mattes.as_ref().map(|m| m.bytes())));
            let alpha = p.alphas.iter().find(|x| x.0 == key).map(|x| x.1.clone()).unwrap_or_else(|| {
                let e = masks::evaluate_one(&shape, &plan.frame, w, h, &p.img, &p.log_l, ev, plan.mattes.as_deref());
                Arc::new(e.data.iter().map(|v| (v.clamp(0.0, 1.0) * 255.0 + 0.5) as u8).collect())
            });
            alphas.push((key, alpha));
            if shown {
                over = (alphas.len() as u32, amount);
            }
            let mut t = mask_terms(&m.adjust);
            if !m.visible {
                t = [0.0; MASK_TERMS];
            }
            for v in &mut t[..MASK_SUMS] {
                *v *= amount;
            }
            t[MASK_SUMS + 3] *= amount;
            terms.push(t);
        }
        p.alphas = alphas;
        let keys: Vec<u64> = p.alphas.iter().map(|x| x.0).collect();
        if keys != self.layer_keys {
            p.dirty |= MASKS;
            self.layer_keys = keys;
            self.layers = p.alphas.iter().map(|x| x.1.clone()).collect();
        } else if !keys.is_empty() && p.dirty & IMG != 0 {
            p.dirty |= MASKS;
        } else if p.dirty & IMG == 0 {
            p.dirty &= !MASKS;
        }

        let fp = FinishParams::new(s, &plan.frame, info, w, h, plan.px_per_long, p.air, req.space);
        if fp.lut.is_some() || fp.peak > 1.0 || !fp.ops.points.is_empty() {
            return None; // nada de esto lo ofrece el editor
        }
        let has = [
            (sg.base, &p.base), (sg.clarity, &p.clar), (sg.texture, &p.tex), (sg.dark, &p.dark),
        ].map(|(need, have)| need.is_some() && have.is_some());
        let (mut b, aux) = block(&fp, &terms, has, sg.chroma.is_some());
        let approx = wb != p.wb;
        if approx {
            b.b("WBD", true);
            b.fs("WBD_M", mul(wb, inverse(p.wb)?).as_flattened());
        }
        b.u("OVER", over.0);
        b.f("OVER_AMT", over.1);
        self.params = b.0;
        self.aux = aux;
        (self.w, self.h) = (w, h);
        let out = p.dirty | if approx && !a.before { APPROX } else { 0 } | if more { MORE } else { 0 };
        p.dirty = 0;
        Some(out)
    }

    fn cur(&self) -> Option<&Prep> {
        self.slots[self.slot].as_ref()
    }

    /// La imagen, RGB en coma flotante de 16 bits.
    pub fn img(&self) -> Vec<u16> {
        self.cur().map_or(Vec::new(), |p| p.img.data.iter().flat_map(|c| [half(c[0]), half(c[1]), half(c[2])]).collect())
    }
    /// Base, claridad, textura y velo, en RGBA de 16 bits.
    pub fn planes(&self) -> Vec<u16> {
        let Some(p) = self.cur() else { return Vec::new() };
        let mut out = vec![0u16; p.w * p.h * 4];
        for (k, s) in [&p.base, &p.clar, &p.tex, &p.dark].into_iter().enumerate() {
            if let Some((_, pl)) = s {
                for (o, v) in out.chunks_exact_mut(4).zip(&pl.data) {
                    o[k] = half(*v);
                }
            }
        }
        out
    }
    pub fn chroma(&self) -> Vec<u16> {
        self.cur().and_then(|p| p.chroma.as_ref()).map_or(Vec::new(), |c| c.1.data.iter().flat_map(|c| [half(c[0]), half(c[1]), half(c[2])]).collect())
    }
    /// Las mascaras, una capa de `w × h` bytes tras otra.
    pub fn masks(&self) -> Vec<u8> {
        self.layers.iter().flat_map(|l| l.iter().copied()).collect()
    }
}

/// Coma flotante de 16 bits (los negativos no aparecen en la imagen, si en los planos).
#[inline]
fn half(v: f32) -> u16 {
    let b = v.to_bits();
    let sign = ((b >> 16) & 0x8000) as u16;
    let a = f32::from_bits(b & 0x7fff_ffff);
    if a < 6.103_515_6e-5 {
        return sign | (a * 16_777_216.0 + 0.5) as u16; // subnormales
    }
    if a >= 65504.0 {
        return sign | 0x7bff;
    }
    sign | ((a.to_bits() + 0x1000 - 0x3800_0000) >> 13) as u16
}

fn mul(a: M3, b: M3) -> M3 {
    std::array::from_fn(|r| std::array::from_fn(|c| (0..3).map(|k| a[r][k] * b[k][c]).sum()))
}
fn inverse(m: M3) -> Option<M3> {
    lightcraft_color::Mat3(m.map(|r| r.map(f64::from))).inverse().map(|m| m.to_f32())
}

/// Parametros y tablas (tono | croma de camara | sRGB | curvas | mascaras).
fn block(fp: &FinishParams, masks: &[[f32; MASK_TERMS]], has: [bool; 4], chroma: bool) -> (Block, Vec<f32>) {
    let mut aux: Vec<f32> = fp.tone.lut().to_vec();
    aux.extend_from_slice(fp.tone.chroma_lut());
    let mut p = Block::new();
    p.u("SRGB_OFF", aux.len() as u32);
    aux.extend_from_slice(&srgb_lut()[..]);
    p.u("CURVE_OFF", aux.len() as u32);
    for l in fp.curves.iter().flatten() {
        aux.extend_from_slice(&l.v);
    }
    p.u("MASK_OFF", aux.len() as u32);
    aux.extend(masks.iter().flatten());
    p.u("W", fp.w as u32);
    p.u("H", fp.h as u32);
    p.u("NMASK", masks.len() as u32);
    p.b("CURVES", fp.curves.is_some());
    for (n, v) in [
        ("REFINE_SAT", fp.refine_sat), ("GAIN", fp.gain), ("EV", fp.ev), ("AIR", fp.air), ("AIR_PRE", fp.air_pre),
        ("HL", fp.hl), ("SH", fp.sh), ("CLAR", fp.clar), ("TEX", fp.tex), ("DEHAZE", fp.dehaze),
        ("SHARPEN", fp.sharpen), ("SHARPEN_MASK", fp.sharpen_mask), ("SHADOW_TINT", fp.shadow_tint),
    ] {
        p.f(n, v);
    }
    for (n, v) in ["HAS_BASE", "HAS_CLAR", "HAS_TEX", "HAS_DARK"].into_iter().zip(has) {
        p.b(n, v);
    }
    p.b("HAS_CHROMA", chroma);
    let ops = &fp.ops;
    p.b("OPS_IDENTITY", ops.is_identity());
    p.f("VIBRANCE", ops.vibrance);
    p.f("SATURATION", ops.saturation);
    p.b("MIXER", ops.mixer);
    p.fs("MIX_HUE", &ops.hue);
    p.fs("MIX_SAT", &ops.sat);
    p.fs("MIX_LUM", &ops.lum);
    p.b("BW", ops.bw.is_some());
    p.fs("BW_MIX", &ops.bw.unwrap_or([0.0; 8]));
    if let Some((wheels, blending, balance)) = &ops.grading {
        p.b("GRADING", true);
        let w: Vec<f32> = wheels.iter().flat_map(|k| [k.a, k.b, k.lum]).collect();
        p.fs("WHEELS", &w);
        p.f("BLENDING", *blending);
        p.f("BALANCE", *balance);
    }
    p.f("SKIN", ops.skin);
    p.fs("BANDH", colorops::band_hues());
    if let Some(v) = &fp.vig {
        p.b("VIG", true);
        for (n, x) in [
            ("VIG_AMOUNT", v.amount), ("VIG_START", v.start), ("VIG_WIDTH", v.width), ("VIG_ASPECT_MIX", v.aspect_mix),
            ("VIG_POWER", v.power), ("VIG_HL", v.highlights),
        ] {
            p.f(n, x);
        }
        p.u("VIG_STYLE", match v.style {
            VignetteStyle::HighlightPriority => 1,
            VignetteStyle::PaintOverlay => 2,
            VignetteStyle::ColorPriority => 0,
        });
    }
    if let Some(m) = &fp.calib {
        p.b("CALIB", true);
        p.fs("CALIB_M", m.as_flattened());
    }
    p.fs("OUT_M", fp.to_out.as_flattened());
    p.fs("OUT_Y", &fp.out_luma);
    if let Some((amt, cell, rough, seed)) = fp.grain {
        p.b("GRAIN", true);
        p.f("GRAIN_AMT", amt);
        p.f("GRAIN_SC", fp.px_per_long as f32 / cell);
        p.f("GRAIN_ROUGH", rough);
        p.u("GRAIN_SEED", seed);
        let long = fp.ow.max(fp.oh);
        let [a, b, c, d, e, f] = fp.out_to_norm.0;
        let (kx, ky) = (fp.ow / long, fp.oh / long);
        p.fs("GRAIN_AFF", &[(a * kx) as f32, (b * ky) as f32, (c * kx) as f32, (d * ky) as f32, (e * kx) as f32, (f * ky) as f32]);
    }
    (p, aux)
}
