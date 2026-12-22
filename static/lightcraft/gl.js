// Acabado del revelado en la GPU (WebGL2): lo que hace que arrastrar un
// deslizador vaya al ritmo de la pantalla y a resolucion completa.
//
// El motor (lightcraft-bridge/src/gpu.rs, en el Worker) prepara la imagen y sus
// planos como texturas en coma flotante; aqui se calcula el color final de
// cada pixel. El sombreador es la traduccion a GLSL de
// crates/gpu/src/wgsl/finish.wgsl de LightCraft (MIT/Apache-2.0), el mismo
// calculo que la CPU usa al guardar. Las constantes (#define) las da el motor
// con gl_header(), para que no puedan desfasarse.
(function () {
  "use strict";

  const VS = "#version 300 es\nvoid main(){vec2 p=vec2(float((gl_VertexID<<1)&2),float(gl_VertexID&2));gl_Position=vec4(p*2.0-1.0,0.0,1.0);}";
  const FS = `
precision highp float;
precision highp int;
precision highp sampler2D;
precision highp sampler2DArray;
uniform uvec4 P[P_VEC4];
uniform sampler2D uImg, uPlanes, uChroma, uAux;
uniform sampler2DArray uMasks;
uniform vec4 uView;   // pixel de la foto = floor((x,y) * zw + xy)
uniform bool uPlain;  // para el histograma: sin la mascara en rojo
out vec4 outColor;

const float PI = 3.14159265358979323846;
const float TAU = 6.28318530717958647692;
const float GREY = 0.18;
const int AUX_W = 1024;

uint pu(int i) { return P[i >> 2][i & 3]; }
float pf(int i) { return uintBitsToFloat(P[i >> 2][i & 3]); }
float aux(int i) { return texelFetch(uAux, ivec2(i % AUX_W, i / AUX_W), 0).r; }
vec3 pv(int i) { return vec3(pf(i), pf(i + 1), pf(i + 2)); }
// Las matrices vienen por filas
vec3 mulp(int i, vec3 v) { return vec3(dot(pv(i), v), dot(pv(i + 3), v), dot(pv(i + 6), v)); }

float sstep(float a, float b, float x) { float t = clamp((x - a) / (b - a), 0.0, 1.0); return t * t * (3.0 - 2.0 * t); }
float remE(float a, float b) { return a - b * floor(a / b); }
float wrapA(float a) { return remE(a + PI, TAU) - PI; }
float lum2020(vec3 c) { return dot(c, vec3(0.2627, 0.6780, 0.0593)); }
float logLum(vec3 c) { return log2(max(lum2020(c), 1e-7) / GREY); }
vec3 cbrt3(vec3 v) { return sign(v) * pow(abs(v), vec3(1.0 / 3.0)); }
const mat3 M_TO_LMS = OK_TO_LMS;
const mat3 M_FROM_LMS = OK_FROM_LMS;
const mat3 M_TO_LAB = OK_TO_LAB;
const mat3 M_FROM_LAB = OK_FROM_LAB;
vec3 oklab(vec3 c) { return M_TO_LAB * cbrt3(M_TO_LMS * c); }
vec3 oklabInv(vec3 lab) { vec3 l = M_FROM_LAB * lab; return M_FROM_LMS * (l * l * l); }

// Tabla de n valores que empieza en o, con x en 0..1
float lut(int o, int n, float x) {
  float f = clamp(x, 0.0, 1.0) * float(n - 1);
  int i = min(int(f), n - 2);
  float a = aux(o + i), b = aux(o + i + 1);
  return a + (b - a) * (f - float(i));
}
float toneApply(float y) {
  if (y <= 0.0) return 0.0;
  float ev = log2(y / GREY);
  float v = lut(0, TONE_N, (ev - TONE_MIN_EV) / (TONE_MAX_EV - TONE_MIN_EV));
  return ev < TONE_MIN_EV ? v * (y / (GREY * TONE_MIN_GAIN)) : v;
}

// Las dos bandas de color entre las que cae el tono h, y cuanto pesa la segunda
int gB0, gB1;
float gS;
void bands(float h) {
  gB0 = 0; gB1 = 0; gS = 0.0;
  for (int i = 0; i < 8; i++) {
    float a = pf(F_BANDH + i), b = pf(F_BANDH + (i + 1) % 8);
    float span = remE(wrapA(b - a), TAU), d = remE(wrapA(h - a), TAU);
    if (d <= span) {
      gB0 = i; gB1 = (i + 1) % 8;
      gS = 0.5 - 0.5 * cos(d / span * PI);
      return;
    }
  }
}
float banded(int o) { return mix(pf(o + gB0), pf(o + gB1), gS); }

vec3 colorOps(vec3 rgb, float localSat, float localHue) {
  if (pu(F_OPS_IDENTITY) != 0u && localSat == 0.0 && localHue == 0.0) return rgb;
  vec3 lab0 = oklab(rgb);
  float l = lab0.x, c = length(lab0.yz);
  float h = c > 0.0 ? atan(lab0.z, lab0.y) : 0.0;
  if (pu(F_MIXER) != 0u) {
    bands(h);
    float cw = min(c / 0.12, 1.0);
    h += banded(F_MIX_HUE) * cw;
    c *= max(1.0 + banded(F_MIX_SAT), 0.0);
    l += banded(F_MIX_LUM) * cw * sqrt(max(l, 0.05));
  }
  float vib = pf(F_VIBRANCE);
  if (vib != 0.0) {
    float low = 1.0 - clamp(c / 0.22, 0.0, 1.0), skin = 1.0;
    if (vib > 0.0) { float q = wrapA(h - pf(F_SKIN)) / 0.35; skin = 1.0 - 0.6 * exp(-(q * q)); }
    c *= max(1.0 + vib * low * low * skin * 1.2, 0.0);
  }
  float sat = pf(F_SATURATION);
  if (sat != 0.0 || localSat != 0.0) c *= max(1.0 + sat + localSat, 0.0);
  h += localHue;
  if (pu(F_BW) != 0u) {
    bands(h);
    l = max(l + banded(F_BW_MIX) * min(c / 0.2, 1.0) * 0.25, 0.0);
    c = 0.0;
  }
  vec3 lab = vec3(l, c * cos(h), c * sin(h));
  if (pu(F_GRADING) != 0u) {
    float m = 0.5 - pf(F_BALANCE) * 0.25, width = 0.15 + pf(F_BLENDING) * 0.5;
    float ws = 1.0 - sstep(m - width, m + width * 0.25, lab.x), wh = sstep(m - width * 0.25, m + width, lab.x);
    vec4 wt = vec4(ws, max(1.0 - ws - wh, 0.0), wh, 1.0);
    for (int k = 0; k < 4; k++) lab += pv(F_WHEELS + 3 * k).zxy * wt[k];
  }
  return oklabInv(lab);
}

vec3 calibrate(vec3 c) {
  if (pu(F_CALIB) != 0u) c = max(mulp(F_CALIB_M, c), vec3(0.0));
  float st = pf(F_SHADOW_TINT);
  if (st != 0.0) {
    float y0 = lum2020(c), w = 1.0 - sstep(-5.0, -0.5, log2(max(y0, 1e-7) / 0.18));
    c.y *= max(1.0 - SHADOW_TINT_K * st * w, 0.0);
    c = c * y0 / max(lum2020(c), 1e-9);
  }
  return c;
}

float max3(vec3 v) { return max(v.x, max(v.y, v.z)); }
float min3(vec3 v) { return min(v.x, min(v.y, v.z)); }
vec3 refineSat(vec3 b, vec3 a, float refine) {
  const vec3 lw = vec3(0.2126, 0.7152, 0.0722);
  float y0 = dot(b, lw), y1 = dot(a, lw);
  float s0 = (max3(b) - min3(b)) / max(y0, 1e-4), s1 = (max3(a) - min3(a)) / max(y1, 1e-4);
  if (s1 <= 1e-6 || s0 <= 1e-6) return a;
  return y1 + (a - y1) * clamp(pow(s0 / s1, 1.0 - refine), 0.0, 4.0);
}

float ghash(int i, int j, uint seed) {
  uint v = (uint(i) * GRAIN_H0) ^ (uint(j) * GRAIN_H1) ^ (seed * GRAIN_H2);
  v ^= v >> 13u; v *= GRAIN_H3; v ^= v >> 15u;
  return float(v & 0xffffu) / 32768.0 - 1.0;
}
float grainNoise(vec2 p, uint seed) {
  vec2 p0 = floor(p), f = p - p0, u = f * f * (3.0 - 2.0 * f);
  int i = int(p0.x), j = int(p0.y);
  return mix(mix(ghash(i, j, seed), ghash(i + 1, j, seed), u.x), mix(ghash(i, j + 1, seed), ghash(i + 1, j + 1, seed), u.x), u.y);
}

void main() {
  ivec2 size = ivec2(int(pu(F_W)), int(pu(F_H)));
  // La fila 0 de la foto es la de arriba
  ivec2 px = clamp(ivec2(floor(gl_FragCoord.xy * uView.zw + uView.xy)), ivec2(0), size - 1);
  float gain = pf(F_GAIN), ev = pf(F_EV);
  vec3 raw = texelFetch(uImg, px, 0).rgb;
  vec4 pl = texelFetch(uPlanes, px, 0);
  float lPre = logLum(raw);
  // Balance de blancos en vivo: la imagen subida lleva otro; los planos se
  // mueven con la luminancia para no inventar detalle
  if (pu(F_WBD) != 0u) {
    float before = lPre;
    raw = max(mulp(F_WBD_M, raw), vec3(0.0));
    lPre = logLum(raw);
    pl.xyz += lPre - before;
  }
  vec3 c = raw * gain;
  float l0 = lPre + ev;
  float basePre = pu(F_HAS_BASE) != 0u ? pl.x : lPre;
  bool hasClar = pu(F_HAS_CLAR) != 0u, hasTex = pu(F_HAS_TEX) != 0u;

  // --- mascaras: suma de sus ajustes, con su alfa
  float lt[MASK_SUMS];
  for (int k = 0; k < MASK_SUMS; k++) lt[k] = 0.0;
  bool tintOn = false;
  vec2 tintDir = vec2(0.0);
  float tintAmt = 0.0, overA = 0.0;
  int nm = int(pu(F_NMASK)), over = int(pu(F_OVER)) - 1;
  for (int m = 0; m < nm; m++) {
    float a = texelFetch(uMasks, ivec3(px, m), 0).r;
    if (a <= 0.0) continue;
    if (m == over) overA = a * pf(F_OVER_AMT);
    int t = int(pu(F_MASK_OFF)) + m * MASK_TERMS;
    for (int k = 0; k < MASK_SUMS; k++) lt[k] += a * aux(t + k);
    if (aux(t + MASK_SUMS) > 0.0) {
      tintOn = true;
      tintDir = vec2(aux(t + MASK_SUMS + 1), aux(t + MASK_SUMS + 2));
      tintAmt = a * aux(t + MASK_SUMS + 3);
    }
  }
  float lExp = lt[0], lTemp = lt[1], lTint = lt[2], lNoise = lt[14];

  // --- muare y defringe locales
  float mt = clamp(lt[15] + 0.5 * max(lNoise, 0.0), -1.0, 1.0);
  if (mt != 0.0 && pu(F_HAS_CHROMA) != 0u) {
    vec3 ch0 = raw / max(lum2020(raw), 1e-6), cb = texelFetch(uChroma, px, 0).rgb;
    c = max((ch0 + (cb - ch0) * mt) * lum2020(c), vec3(0.0));
  }
  float df = clamp(lt[16], 0.0, 1.0);
  if (df > 0.0 && hasTex) {
    float yd = max(lum2020(c), 1e-6), purple = (min(c.x, c.z) - c.y) / yd, green = (c.y - max(c.x, c.z)) / yd;
    float k = df * sstep(0.04, 0.3, abs(lPre - pl.z)) * max(sstep(0.02, 0.2, purple), sstep(0.02, 0.2, green));
    if (k > 0.0) c += (lum2020(c) - c) * k;
  }

  // --- neblina
  float dz = pf(F_DEHAZE) + lt[10];
  if (dz != 0.0 && pu(F_HAS_DARK) != 0u) {
    float d = clamp(pl.w / pf(F_AIR_PRE), 0.0, 1.0), air = pf(F_AIR);
    if (dz > 0.0) {
      float t = max(1.0 - 0.95 * min(dz, 1.0) * d, 0.12);
      c = max((c - air * (1.0 - t)) / t, vec3(0.0));
    } else {
      c += (air * 0.9 - c) * (min(-dz, 1.0) * 0.7 * (0.35 + 0.65 * d));
    }
  }

  // --- exposicion, temperatura y matiz locales
  if (lExp != 0.0) c *= exp2(lExp);
  if (lTemp != 0.0 || lTint != 0.0) {
    float y0 = lum2020(c);
    c *= vec3(1.0 + 0.3 * lTemp, 1.0 - 0.22 * lTint, max(1.0 - 0.3 * lTemp, 0.0));
    c = c * y0 / max(lum2020(c), 1e-9);
  }

  // --- tono local, en luminancia logaritmica
  float l1 = (dz != 0.0 || lExp != 0.0) ? logLum(c) : l0;
  float base = basePre + ev + (l1 - l0), delta = 0.0;
  float hh = pf(F_HL) + lt[4], ss = pf(F_SH) + lt[5];
  if (hh != 0.0 || ss != 0.0) {
    float ws = 1.0 - sstep(-4.8, 0.3, base);
    delta += ss * 1.7 * ws * sqrt(ws) + hh * 1.7 * sstep(-1.0, 2.8, base);
  }
  if (lt[6] != 0.0) delta += lt[6] * 0.8 * sstep(0.5, 3.0, l1);
  if (lt[7] != 0.0) delta += lt[7] * 0.8 * (1.0 - sstep(-6.0, -1.5, l1));
  if (lt[3] != 0.0) delta += lt[3] * 0.14 * clamp(l1, -6.0, 4.0);
  float cl = pf(F_CLAR) + lt[9];
  if (cl != 0.0 && hasClar) {
    float q = base / 3.2;
    delta += cl * 0.85 * clamp(lPre - pl.y, -2.5, 2.5) * (0.35 + 0.65 * exp(-(q * q)));
  }
  float tx = pf(F_TEX) + lt[8], sp = lt[13] * 0.6 + pf(F_SHARPEN);
  float det = lPre - pl.z;
  if ((tx != 0.0 || sp != 0.0) && hasTex) {
    delta += tx * 1.1 * clamp(det, -1.0, 1.0) * (1.0 - 0.6 * sstep(0.4, 1.6, abs(det)));
    if (sp != 0.0) {
      float sm = pf(F_SHARPEN_MASK), mk = sm > 0.0 ? sstep(sm * 0.25, sm * 0.25 + 0.15, abs(det)) : 1.0;
      delta += sp * 1.3 * clamp(det, -0.8, 0.8) * mk;
    }
  }
  if (lNoise != 0.0 && hasTex) delta -= clamp(lNoise, -1.0, 1.0) * 0.9 * det * (1.0 - sstep(0.1, 0.5, abs(det)));
  if (delta != 0.0) c *= exp2(delta);

  c = calibrate(c);

  // --- mapa de tono sobre la luminancia
  float yl = lum2020(c), o = toneApply(yl);
  vec3 d = yl > 1e-9 ? c * o / yl : vec3(0.0);
  float ck = lut(TONE_N, CHROMA_N, o);
  if (ck != 1.0) d = o + (d - o) * ck;
  float mx = max3(d);
  if (mx > 1.0) d += (o - d) * clamp((mx - 1.0) / max(mx - o, 1e-6), 0.0, 1.0);

  // --- color
  d = colorOps(d, lt[11], lt[12]);
  if (tintOn) d = oklabInv(oklab(d) + vec3(0.0, tintDir * 0.08 * tintAmt));

  // --- viñeta
  if (pu(F_VIG) != 0u) {
    vec2 fs = vec2(size), uv = (vec2(px) + 0.5) / fs * 2.0 - 1.0;
    float aspect = fs.x / fs.y, amount = pf(F_VIG_AMOUNT), ma = pf(F_VIG_ASPECT_MIX), power = pf(F_VIG_POWER);
    vec2 s = vec2(1.0 + (aspect - 1.0) * ma, 1.0 + (1.0 / aspect - 1.0) * ma);
    vec2 a = abs(uv * max(s, vec2(1.0)) / max(s.x, s.y));
    float dist = pow(pow(a.x, power) + pow(a.y, power), 1.0 / power);
    float t = sstep(pf(F_VIG_START), pf(F_VIG_START) + pf(F_VIG_WIDTH), dist);
    if (t > 0.0) {
      if (amount < 0.0) {
        float f = 1.0 + amount * t;
        if (pu(F_VIG_STYLE) == 1u) f += (1.0 - f) * pf(F_VIG_HL) * sstep(0.4, 1.0, clamp(lum2020(d), 0.0, 1.0));
        d *= f;
      } else {
        d += (1.0 - d) * amount * t * 0.85;
      }
    }
  }

  // --- a sRGB, desaturando lo que no cabe
  vec3 r = mulp(F_OUT_M, d);
  float yy = clamp(dot(pv(F_OUT_Y), r), 0.0, 1.0), tg = 1.0;
  for (int k = 0; k < 3; k++) {
    if (r[k] < 0.0) tg = min(tg, yy / max(yy - r[k], 1e-9));
    else if (r[k] > 1.0) tg = min(tg, (1.0 - yy) / max(r[k] - yy, 1e-9));
  }
  if (tg < 1.0) r = yy + (r - yy) * tg;

  // --- codificacion, curvas y grano
  int so = int(pu(F_SRGB_OFF));
  vec3 e = vec3(lut(so, SRGB_N + 1, r.x), lut(so, SRGB_N + 1, r.y), lut(so, SRGB_N + 1, r.z));
  if (pu(F_CURVES) != 0u) {
    int co = int(pu(F_CURVE_OFF));
    vec3 e0 = e;
    e = vec3(lut(co, CURVE_N, e.x), lut(co + CURVE_N, CURVE_N, e.y), lut(co + 2 * CURVE_N, CURVE_N, e.z));
    float rs = pf(F_REFINE_SAT);
    if (rs < 1.0) e = refineSat(e0, e, rs);
  }
  if (pu(F_GRAIN) != 0u) {
    vec2 q = vec2(px) + 0.5;
    vec2 gp = vec2(pf(F_GRAIN_AFF) * q.x + pf(F_GRAIN_AFF + 2) * q.y + pf(F_GRAIN_AFF + 4),
                   pf(F_GRAIN_AFF + 1) * q.x + pf(F_GRAIN_AFF + 3) * q.y + pf(F_GRAIN_AFF + 5)) * pf(F_GRAIN_SC);
    float rough = pf(F_GRAIN_ROUGH);
    uint seed = pu(F_GRAIN_SEED);
    float g = grainNoise(gp, seed) * (1.0 - rough * 0.5) + grainNoise(gp * 2.3, seed ^ 0x55u) * rough * 0.7;
    float lum = dot(e, vec3(0.2126, 0.7152, 0.0722));
    e += pf(F_GRAIN_AMT) * g * (0.35 + 2.6 * lum * (1.0 - lum));
  }
  e = clamp(e, 0.0, 1.0);
  if (overA > 0.0 && !uPlain) e = mix(e, vec3(255.0, 48.0, 64.0) / 255.0, overA * 0.55);
  outColor = vec4(e, 1.0);
}`;

  const IMG = 1, PLANES = 2, MASKS = 4, CHROMA = 8;
  const HIST_W = 320;

  // canvas: donde se pinta. header: gl_header() del motor.
  // Devuelve null si este navegador no puede (sin WebGL2). onLost: el
  // sistema quito la GPU y la ha devuelto vacia: hay que volver a subirlo todo.
  function create(canvas, header, onLost) {
    const gl = canvas.getContext("webgl2", { alpha: true, antialias: false, depth: false, stencil: false,
                                             powerPreference: "high-performance", preserveDrawingBuffer: false });
    if (!gl) return null;
    let prog, U, tex, fbo, histTex, pbo, histSize = [0, 0], sync = null, lost = false;
    let auxTex, auxH = 0, last = null;
    const slots = [{}, {}];

    function shader(type, src) {
      const s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      return s;
    }
    // El sombreador se compila en segundo plano cuando el navegador sabe: en
    // Windows puede tardar un segundo la primera vez, y asi no congela nada
    let fs = null;
    function compile() {
      prog = gl.createProgram();
      fs = shader(gl.FRAGMENT_SHADER, "#version 300 es\n" + header + FS);
      gl.attachShader(prog, shader(gl.VERTEX_SHADER, VS));
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      const ext = gl.getExtension("KHR_parallel_shader_compile");
      return new Promise((ok) => {
        const poll = () => (!ext || gl.isContextLost() || gl.getProgramParameter(prog, ext.COMPLETION_STATUS_KHR)) ? ok() : setTimeout(poll, 10);
        poll();
      }).then(setup);
    }
    function setup() {
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS))
        throw new Error("sombreador: " + (gl.getShaderInfoLog(fs) || gl.getProgramInfoLog(prog)));
      gl.useProgram(prog);
      U = {};
      for (const n of ["P", "uImg", "uPlanes", "uChroma", "uAux", "uMasks", "uView", "uPlain"]) U[n] = gl.getUniformLocation(prog, n);
      ["uImg", "uPlanes", "uChroma", "uAux", "uMasks"].forEach((n, i) => gl.uniform1i(U[n], i));
      gl.bindVertexArray(gl.createVertexArray());
      gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
      gl.disable(gl.DITHER);
      auxTex = texture(gl.TEXTURE_2D); auxH = 0;
      slots[0] = {}; slots[1] = {};
      histTex = texture(gl.TEXTURE_2D); histSize = [0, 0];
      fbo = gl.createFramebuffer();
      pbo = gl.createBuffer();
      // Texturas de relleno: un muestreador sin textura valida es un error
      tex = { d2: texture(gl.TEXTURE_2D), arr: texture(gl.TEXTURE_2D_ARRAY) };
      gl.bindTexture(gl.TEXTURE_2D, tex.d2);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array(4));
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, tex.arr);
      gl.texImage3D(gl.TEXTURE_2D_ARRAY, 0, gl.R8, 1, 1, 1, 0, gl.RED, gl.UNSIGNED_BYTE, new Uint8Array(1));
    }
    function texture(target) {
      const t = gl.createTexture();
      gl.bindTexture(target, t);
      for (const p of [gl.TEXTURE_MIN_FILTER, gl.TEXTURE_MAG_FILTER]) gl.texParameteri(target, p, gl.NEAREST);
      for (const p of [gl.TEXTURE_WRAP_S, gl.TEXTURE_WRAP_T]) gl.texParameteri(target, p, gl.CLAMP_TO_EDGE);
      return t;
    }
    // Sube a una textura; si el tamano no cambia, reutiliza su memoria
    function upload(s, name, w, h, internal, format, data) {
      let t = s[name];
      gl.activeTexture(gl.TEXTURE7);
      if (t && t.w === w && t.h === h) {
        gl.bindTexture(gl.TEXTURE_2D, t.t);
        gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, w, h, format, gl.HALF_FLOAT, data);
        return;
      }
      if (t) gl.deleteTexture(t.t);
      t = s[name] = { t: texture(gl.TEXTURE_2D), w, h };
      gl.texImage2D(gl.TEXTURE_2D, 0, internal, w, h, 0, format, gl.HALF_FLOAT, data);
    }

    // r: respuesta "frame" del Worker
    function draw(r) {
      if (lost || gl.isContextLost()) return false;
      const s = slots[r.slot], n = r.w * r.h;
      if (r.img) upload(s, "img", r.w, r.h, gl.RGB16F, gl.RGB, r.img);
      if (r.planes) upload(s, "planes", r.w, r.h, gl.RGBA16F, gl.RGBA, r.planes);
      if (r.chroma) upload(s, "chroma", r.w, r.h, gl.RGB16F, gl.RGB, r.chroma);
      gl.activeTexture(gl.TEXTURE7);
      if (r.masks) {
        const layers = r.masks.length / n;
        if (s.masks) { gl.deleteTexture(s.masks); s.masks = null; }
        if (layers) {
          s.masks = texture(gl.TEXTURE_2D_ARRAY);
          gl.texImage3D(gl.TEXTURE_2D_ARRAY, 0, gl.R8, r.w, r.h, layers, 0, gl.RED, gl.UNSIGNED_BYTE, r.masks);
        }
      }
      const h = Math.ceil(r.aux.length / 1024), data = new Float32Array(h * 1024);
      data.set(r.aux);
      gl.bindTexture(gl.TEXTURE_2D, auxTex);
      if (h === auxH) gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, 1024, h, gl.RED, gl.FLOAT, data);
      else { gl.texImage2D(gl.TEXTURE_2D, 0, gl.R32F, 1024, h, 0, gl.RED, gl.FLOAT, data); auxH = h; }
      if (canvas.width !== r.w || canvas.height !== r.h) { canvas.width = r.w; canvas.height = r.h; }
      last = { slot: r.slot, params: r.params, w: r.w, h: r.h };
      paint();
      return true;
    }
    function bind() {
      const s = slots[last.slot], t2 = (x) => x ? x.t : tex.d2;
      [t2(s.img), t2(s.planes), t2(s.chroma), auxTex].forEach((t, i) => {
        gl.activeTexture(gl.TEXTURE0 + i);
        gl.bindTexture(gl.TEXTURE_2D, t);
      });
      gl.activeTexture(gl.TEXTURE4);
      gl.bindTexture(gl.TEXTURE_2D_ARRAY, s.masks || tex.arr);
      gl.uniform4uiv(U.P, last.params);
    }
    function paint() {
      bind();
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, last.w, last.h);
      gl.uniform1i(U.uPlain, 0);
      gl.uniform4f(U.uView, 0, last.h, 1, -1);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    // Histograma (R, G, B y luminancia, 256 cajas) de una version pequena de
    // lo ultimo pintado. Se lee sin parar la GPU: cb llega un poco despues.
    // Si aun hay uno en camino, se repite al acabar: el ultimo es el que vale.
    let again = false;
    function histogram(cb) {
      if (lost || !last) return;
      if (sync) { again = true; return; }
      again = false;
      const w = Math.min(HIST_W, last.w), h = Math.max(1, Math.round(w * last.h / last.w));
      bind();
      gl.activeTexture(gl.TEXTURE7);
      gl.bindTexture(gl.TEXTURE_2D, histTex);
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pbo);
      if (histSize[0] !== w || histSize[1] !== h) {
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, histTex, 0);
        gl.bufferData(gl.PIXEL_PACK_BUFFER, w * h * 4, gl.STREAM_READ);
        histSize = [w, h];
      }
      gl.viewport(0, 0, w, h);
      gl.uniform1i(U.uPlain, 1);
      gl.uniform4f(U.uView, 0, 0, last.w / w, last.h / h);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      gl.readPixels(0, 0, w, h, gl.RGBA, gl.UNSIGNED_BYTE, 0);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
      gl.flush();
      const poll = () => {
        if (lost || !sync) { sync = null; return; }
        const st = gl.clientWaitSync(sync, 0, 0);
        if (st === gl.TIMEOUT_EXPIRED) { setTimeout(poll, 8); return; }
        gl.deleteSync(sync); sync = null;
        if (st === gl.WAIT_FAILED) return;
        const px = new Uint8Array(w * h * 4), out = new Uint32Array(1024);
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pbo);
        gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, px);
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
        for (let i = 0; i < px.length; i += 4) {
          const a = px[i], b = px[i + 1], c = px[i + 2];
          out[a]++; out[256 + b]++; out[512 + c]++;
          out[768 + Math.min(255, Math.round(0.2126 * a + 0.7152 * b + 0.0722 * c))]++;
        }
        cb(out);
        if (again) histogram(cb);
      };
      setTimeout(poll, 4);
    }

    // Suelta la memoria de la foto (al cerrar el editor)
    function free() {
      if (lost) return;
      for (const s of slots) {
        for (const k of ["img", "planes", "chroma"]) if (s[k]) gl.deleteTexture(s[k].t);
        if (s.masks) gl.deleteTexture(s.masks);
      }
      slots[0] = {}; slots[1] = {}; last = null;
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
    }

    canvas.addEventListener("webglcontextlost", (e) => { e.preventDefault(); lost = true; sync = null; });
    canvas.addEventListener("webglcontextrestored", () => {
      compile().then(() => { lost = false; if (onLost) onLost(); }, () => { /* sigue perdido */ });
    });
    const info = gl.getExtension("WEBGL_debug_renderer_info");
    const soft = /swiftshader|llvmpipe|basic render|software/i.test(info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : "");
    // ready: el sombreador esta listo (o falla, y entonces no hay GPU)
    return { gl, soft, ready: compile(), draw, paint, histogram, free, isLost: () => lost, IMG, PLANES, MASKS, CHROMA };
  }

  window.LightCraftGL = { create };
})();
