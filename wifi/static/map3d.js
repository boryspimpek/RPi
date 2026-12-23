// Mapa 3D historii Wi-Fi: w środku Pi („Ty”), wokół sieci w odległości
// zależnej od sygnału, kąt = kanał (2.4 GHz z jednej strony, 5 GHz z drugiej).
// Klik w sieć rozwija jej klientów, klik w środek — urządzenia bez sieci.
// Uwaga: SSID i nazwy pochodzą z eteru (każdy może tak nazwać sieć), więc
// do DOM trafiają wyłącznie przez textContent, nigdy przez innerHTML.

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { EffectComposer } from "three/addons/postprocessing/EffectComposer.js";
import { RenderPass } from "three/addons/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/addons/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/addons/postprocessing/OutputPass.js";
import { CSS2DRenderer, CSS2DObject } from "three/addons/renderers/CSS2DRenderer.js";

// ---- skala ----
const SIG_NEAR = -30, SIG_FAR = -95;   // dBm: tak mocno = tuż obok, tak słabo = na skraju
const R_MIN = 9, R_MAX = 90;           // promień mapy
const CH24 = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14];
const CH5 = [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128,
             132, 136, 140, 144, 149, 153, 157, 161, 165];
const COL = { c24: 0x22d3ee, c5: 0xa78bfa, open: 0xfb923c, me: 0x7dd3fc,
              now: 0x4ade80, past: 0x64748b, grid: 0x0ea5e9 };
const REFRESH_MS = 30000;
const FPS_CAP = 30;                    // więcej nie widać, a Pi oszczędza połowę pracy
const BLOOM = { strength: 0.45, radius: 0.35, threshold: 0.3 };   // próg: świecą tylko jasne rdzenie

const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const sigT = s => clamp((SIG_NEAR - s) / (SIG_NEAR - SIG_FAR), 0, 1);   // 0 = blisko, 1 = daleko
const radius = s => R_MIN + sigT(s) * (R_MAX - R_MIN);
const ease = t => t < .5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
function hash(str, salt = 0) {       // stabilne [0,1) z adresu, żeby nic nie skakało
  let h = 2166136261 ^ salt;
  for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); }
  return ((h >>> 0) % 100000) / 100000;
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = String(text);
  return e;
}
const dbm = v => v === null || v === undefined ? "—" : Math.round(v) + " dBm";
const ago = t => {
  const s = Date.now() / 1000 - t;
  if (s < 90) return "teraz";
  if (s < 3600) return Math.round(s / 60) + " min temu";
  if (s < 86400) return Math.round(s / 3600) + " h temu";
  return Math.round(s / 86400) + " d temu";
};
const isOpen = a => !a.security || /^(OPN|-|)$/.test(a.security.trim());

// kąt na mapie: 2.4 GHz w górnej połowie, 5 GHz w dolnej, sąsiednie kanały obok siebie
function channelAngle(ch) {
  let i = CH24.indexOf(ch);
  if (i >= 0) return Math.PI * (0.06 + 0.88 * i / (CH24.length - 1));
  i = CH5.indexOf(ch);
  if (i >= 0) return Math.PI * (1.06 + 0.88 * i / (CH5.length - 1));
  return null;
}
const SECTOR = { 24: Math.PI * 0.88 / (CH24.length - 1), 5: Math.PI * 0.88 / (CH5.length - 1) };

// ---- stan ----
let root, scene, camera, renderer, labels, composer, bloom, controls;
let netGroup, expGroup, hoverLabel, ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
let raf = 0, visible = false, built = false, lastT = 0, reloadTimer = 0, fpsN = 0, fpsT = 0;
let data = null, nodes = [], pickables = [], selected = null, hovered = null, highlight = null;
let tween = null, expandAnim = [];
const meObj = {};
const opts = { days: "1", sig: "max", minSig: -95, onlyClients: false, labels: "strong",
               bloom: true, spin: false };
const SAVED = ["sig", "labels", "bloom", "spin", "onlyClients"];   // zapamiętane w przeglądarce
try { Object.assign(opts, JSON.parse(localStorage.getItem("m3d-opts") || "{}")); } catch (e) {}
function saveOpts() {
  try { localStorage.setItem("m3d-opts", JSON.stringify(Object.fromEntries(SAVED.map(k => [k, opts[k]])))); } catch (e) {}
}
const ui = {};

// ---- budowa sceny ----
function build(container) {
  root = el("div", "m3d");
  container.appendChild(root);
  injectStyle();

  scene = new THREE.Scene();
  scene.background = new THREE.Color(0x01040a);
  scene.fog = new THREE.FogExp2(0x01040a, 0.0032);
  camera = new THREE.PerspectiveCamera(55, 1, 0.1, 2000);
  camera.position.set(0, 95, 125);

  // bez antialiasu: obraz i tak idzie przez composer, a programowo to drogie
  renderer = new THREE.WebGLRenderer({ antialias: false, powerPreference: "high-performance" });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
  root.appendChild(renderer.domElement);

  labels = new CSS2DRenderer();
  labels.domElement.className = "m3d-labels";
  root.appendChild(labels.domElement);

  composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), BLOOM.strength, BLOOM.radius, BLOOM.threshold);
  const bloomSize = bloom.setSize.bind(bloom);
  bloom.setSize = (w, h) => bloomSize(Math.round(w / 2), Math.round(h / 2));   // poświata w pół rozdzielczości
  composer.addPass(bloom);
  composer.addPass(new OutputPass());

  controls = new OrbitControls(camera, labels.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.maxDistance = 320;
  controls.minDistance = 4;
  controls.maxPolarAngle = Math.PI * 0.495;   // nie schodzimy pod podłogę
  controls.screenSpacePanning = false;        // przesuw jak po mapie
  controls.autoRotateSpeed = 0.4;
  controls.addEventListener("start", () => { tween = null; });

  buildStatic();
  netGroup = new THREE.Group(); scene.add(netGroup);
  expGroup = new THREE.Group(); scene.add(expGroup);

  hoverLabel = new CSS2DObject(el("div", "m3d-tip"));
  hoverLabel.visible = false;
  scene.add(hoverLabel);

  buildHud();
  bindPointer();
  new ResizeObserver(resize).observe(root);
  document.addEventListener("visibilitychange", () => visible && !document.hidden ? start() : stop());
  built = true;
}

function ringPoints(r, seg = 160, y = 0) {
  const pts = [];
  for (let i = 0; i <= seg; i++) {
    const a = i / seg * Math.PI * 2;
    pts.push(new THREE.Vector3(Math.cos(a) * r, y, Math.sin(a) * r));
  }
  return pts;
}
function lineMat(color, opacity) {
  return new THREE.LineBasicMaterial({ color, transparent: true, opacity, depthWrite: false });
}
function label(text, cls, pos) {
  const o = new CSS2DObject(el("div", cls, text));
  o.position.copy(pos);
  return o;
}

function buildStatic() {
  const polar = new THREE.PolarGridHelper(R_MAX, 24, 1, 96, COL.grid, COL.grid);
  polar.material.transparent = true; polar.material.opacity = 0.07; polar.material.depthWrite = false;
  scene.add(polar);

  // pierścienie co 10 dBm
  for (let s = -40; s >= -90; s -= 10) {
    const r = radius(s);
    const g = new THREE.BufferGeometry().setFromPoints(ringPoints(r));
    scene.add(new THREE.Line(g, lineMat(COL.grid, s % 20 === 0 ? 0.32 : 0.18)));
    scene.add(label(s + " dBm", "m3d-ring", new THREE.Vector3(r * 0.707, 0, r * 0.707)));
  }
  scene.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(ringPoints(R_MAX + 2)),
                           lineMat(COL.grid, 0.5)));
  // podział pasm
  const div = new THREE.BufferGeometry().setFromPoints(
    [new THREE.Vector3(-R_MAX - 6, 0, 0), new THREE.Vector3(R_MAX + 6, 0, 0)]);
  scene.add(new THREE.Line(div, lineMat(COL.grid, 0.25)));
  scene.add(label("2.4 GHz", "m3d-band c24", new THREE.Vector3(0, 0, R_MAX + 16)));
  scene.add(label("5 GHz", "m3d-band c5", new THREE.Vector3(0, 0, -R_MAX - 16)));

  // gwiezdny pył
  const n = 1800, p = new Float32Array(n * 3);
  for (let i = 0; i < n; i++) {
    const r = 250 + Math.random() * 600, th = Math.random() * Math.PI * 2, ph = Math.acos(Math.random() * 1.6 - 0.6);
    p[i * 3] = r * Math.sin(ph) * Math.cos(th); p[i * 3 + 1] = r * Math.cos(ph); p[i * 3 + 2] = r * Math.sin(ph) * Math.sin(th);
  }
  const sg = new THREE.BufferGeometry(); sg.setAttribute("position", new THREE.BufferAttribute(p, 3));
  scene.add(new THREE.Points(sg, new THREE.PointsMaterial({ color: 0x7dd3fc, size: 1.1, transparent: true,
                                                            opacity: 0.55, depthWrite: false, fog: false })));

  // wiązka radaru
  const c = document.createElement("canvas"); c.width = c.height = 512;
  const ctx = c.getContext("2d");
  if (ctx.createConicGradient) {
    const g = ctx.createConicGradient(0, 256, 256);
    g.addColorStop(0, "rgba(56,189,248,0.2)"); g.addColorStop(0.09, "rgba(56,189,248,0.0)");
    g.addColorStop(1, "rgba(56,189,248,0.0)");
    ctx.fillStyle = g; ctx.beginPath(); ctx.arc(256, 256, 256, 0, Math.PI * 2); ctx.fill();
  }
  const sweep = new THREE.Mesh(new THREE.PlaneGeometry(R_MAX * 2, R_MAX * 2),
    new THREE.MeshBasicMaterial({ map: new THREE.CanvasTexture(c), transparent: true, depthWrite: false,
                                  blending: THREE.AdditiveBlending, side: THREE.DoubleSide }));
  sweep.rotation.x = Math.PI / 2; sweep.position.y = 0.05;
  scene.add(sweep); meObj.sweep = sweep;

  // „Ty”: rdzeń + obracające się pierścienie
  const me = new THREE.Group(); scene.add(me); meObj.group = me;
  const core = new THREE.Mesh(new THREE.SphereGeometry(1.6, 32, 16),
                              new THREE.MeshBasicMaterial({ color: 0xe0f2fe }));
  core.position.y = 2.2; core.userData = { kind: "me" }; me.add(core); meObj.core = core;
  meObj.rings = [];
  [[3.0, 0.08], [4.2, 0.06], [5.6, 0.05]].forEach(([r, t], i) => {
    const m = new THREE.Mesh(new THREE.TorusGeometry(r, t, 8, 96),
      new THREE.MeshBasicMaterial({ color: COL.me, transparent: true, opacity: 0.85 - i * 0.2 }));
    m.position.y = 2.2; m.rotation.x = Math.PI / 2 + (i - 1) * 0.5; me.add(m); meObj.rings.push(m);
  });
  const hit = new THREE.Mesh(new THREE.SphereGeometry(6, 12, 8), new THREE.MeshBasicMaterial({ visible: false }));
  hit.position.y = 2.2; hit.userData = { kind: "me" }; me.add(hit); meObj.hit = hit;
  me.add(label("TY · RPi", "m3d-me", new THREE.Vector3(0, 9, 0)));
  // impuls rozchodzący się po podłodze
  const pulse = new THREE.Mesh(new THREE.RingGeometry(0.985, 1, 128),
    new THREE.MeshBasicMaterial({ color: COL.me, transparent: true, side: THREE.DoubleSide, depthWrite: false }));
  pulse.rotation.x = -Math.PI / 2; pulse.position.y = 0.1; scene.add(pulse); meObj.pulse = pulse;
}

// ---- sieci ----
const SHARED = {
  core: new THREE.SphereGeometry(1, 20, 12),
  shell: new THREE.IcosahedronGeometry(1, 1),
  hit: new THREE.SphereGeometry(1, 8, 6),
  dot: new THREE.CircleGeometry(0.5, 16),
  client: new THREE.OctahedronGeometry(1, 0),
};

function disposeGroup(g) {
  g.traverse(o => {
    if (o.isCSS2DObject) o.element.remove();
    if (o.geometry && !Object.values(SHARED).includes(o.geometry)) o.geometry.dispose();
    if (o.material) o.material.dispose();
  });
  g.clear();
}

function apSignal(a) { return opts.sig === "max" ? (a.signal_max ?? a.signal) : (a.signal ?? a.signal_max); }
function devSignal(d) { return opts.sig === "max" ? (d.sig_max ?? d.sig_avg) : (d.sig_avg ?? d.sig_max); }

function rebuild() {
  disposeGroup(netGroup);
  nodes = []; pickables = [meObj.hit];
  if (!data) return;
  const byAp = {};
  for (const d of data.devices) (byAp[d.bssid] = byAp[d.bssid] || []).push(d);

  let shown = 0, noSig = 0;
  for (const a of data.aps) {
    const s = apSignal(a);
    if (s === null || s === undefined) { noSig++; continue; }
    const clients = byAp[a.bssid] || [];
    if (s < opts.minSig || (opts.onlyClients && !clients.length)) continue;
    shown++;
    let ang = channelAngle(a.channel);
    if (ang === null) ang = hash(a.bssid) * Math.PI * 2;
    else ang += (hash(a.bssid) - 0.5) * (a.channel <= 14 ? SECTOR[24] : SECTOR[5]) * 0.85;
    const r = radius(s);
    const y = 1.5 + hash(a.bssid, 7) * 7;
    const pos = new THREE.Vector3(Math.cos(ang) * r, y, Math.sin(ang) * r);
    const color = isOpen(a) ? COL.open : (a.channel > 14 ? COL.c5 : COL.c24);
    const size = 0.7 + Math.min(1.6, Math.sqrt(clients.length) * 0.35);
    const hidden = !a.ssid;

    const g = new THREE.Group(); g.position.copy(pos);
    const coreM = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: hidden ? 0.45 : 1 });
    const core = new THREE.Mesh(SHARED.core, coreM); core.scale.setScalar(size * 0.55); g.add(core);
    const shellM = new THREE.MeshBasicMaterial({ color, wireframe: true, transparent: true, opacity: hidden ? 0.2 : 0.45 });
    const shell = new THREE.Mesh(SHARED.shell, shellM); shell.scale.setScalar(size * 1.25); g.add(shell);
    const hit = new THREE.Mesh(SHARED.hit, new THREE.MeshBasicMaterial({ visible: false }));
    hit.scale.setScalar(Math.max(2.2, size * 1.8)); g.add(hit);
    // pionowa nić do podłogi i znacznik na niej
    const stemG = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, -y, 0)]);
    const stemM = lineMat(color, 0.22); g.add(new THREE.Line(stemG, stemM));
    const dotM = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.35, depthWrite: false });
    const dot = new THREE.Mesh(SHARED.dot, dotM); dot.rotation.x = -Math.PI / 2; dot.position.y = -y + 0.06; g.add(dot);

    const lab = new CSS2DObject(el("div", "m3d-ap", hidden ? "(ukryta)" : a.ssid));
    lab.position.set(0, size * 1.4 + 1.2, 0); g.add(lab);

    const node = { a, clients, pos, color, size, g, core, shell, mats: [coreM, shellM, stemM, dotM],
                   base: [coreM.opacity, shellM.opacity, stemM.opacity, dotM.opacity], lab, sig: s,
                   spin: (hash(a.bssid, 3) - 0.5) * 0.8 };
    hit.userData = { kind: "ap", node };
    pickables.push(hit);
    nodes.push(node);
    netGroup.add(g);
  }
  data._shown = shown; data._noSig = noSig;
  applyLabels();
  const keep = selected;
  selected = null;
  if (keep === "me") select("me", false);
  else if (keep) { const n = nodes.find(n => n.a.bssid === keep); if (n) select(n, false); }
  if (!selected) { clearExpand(); renderPanel(); }
  renderStats();
}

const STRONG_LABELS = 14;          // „silne”: tyle najbliższych sieci + te z wieloma klientami
function applyLabels() {
  const top = new Set([...nodes].sort((x, y) => y.sig - x.sig).slice(0, STRONG_LABELS));
  for (const n of nodes) {
    const on = n === selected || (opts.labels === "all") ||
               (opts.labels === "strong" && !selected && (top.has(n) || n.clients.length >= 6));
    n.lab.visible = on;
    n.lab.element.classList.toggle("sel", n === selected);
  }
}

// ---- rozwijanie klientów ----
function clearExpand() { disposeGroup(expGroup); expandAnim = []; }

function fib(i, n, minY) {           // równomiernie po górnej czaszy
  const y = minY + (1 - minY) * (1 - (i + 0.5) / n);
  const r = Math.sqrt(1 - y * y), th = i * 2.399963;
  return new THREE.Vector3(Math.cos(th) * r, y, Math.sin(th) * r);
}

function expand(origin, list, scaleFn, animate) {
  clearExpand();
  list = [...list].sort((x, y) => (devSignal(y) ?? -999) - (devSignal(x) ?? -999));
  const many = list.length > 24;
  list.forEach((d, i) => {
    const s = devSignal(d);
    const len = scaleFn(s ?? SIG_FAR);
    const end = fib(i, Math.max(list.length, 6), 0.12).multiplyScalar(len).add(origin);
    const color = d.now ? COL.now : COL.past;
    const lg = new THREE.BufferGeometry().setFromPoints([origin.clone(), animate ? origin.clone() : end.clone()]);
    const line = new THREE.Line(lg, lineMat(color, d.now ? 0.75 : 0.35));
    expGroup.add(line);
    const m = new THREE.Mesh(SHARED.client, new THREE.MeshBasicMaterial({ color, transparent: true,
                                                                         opacity: d.now ? 1 : 0.6 }));
    m.scale.setScalar(d.now ? 0.55 : 0.42);
    m.position.copy(animate ? origin : end);
    m.userData = { kind: "client", d, end };
    expGroup.add(m); pickables.push(m);
    const name = clientName(d);
    const lab = new CSS2DObject(el("div", "m3d-cl" + (d.now ? " now" : ""), name.length > 24 ? name.slice(0, 23) + "…" : name));
    const sub = el("span", "", dbm(s)); lab.element.appendChild(sub);
    lab.position.set(0, 1.1, 0); lab.visible = !many; m.add(lab);
    m.userData.lab = lab;
    if (animate) expandAnim.push({ line, m, origin: origin.clone(), end, t0: performance.now() + i * 35, dur: 650 });
  });
}

function clientName(d) {
  return d.name || d.vendor || (d.random ? "losowy MAC" : d.mac);
}

function select(target, animate = true) {
  pickables = pickables.filter(p => p.userData.kind !== "client");
  if (target === selected && animate) target = null;    // ponowny klik zwija
  selected = target;
  highlight = null;
  for (const n of nodes) {
    const dim = selected && selected !== n;
    n.mats.forEach((m, i) => { m.opacity = n.base[i] * (dim ? 0.22 : 1); });
  }
  if (!selected) {
    clearExpand(); applyLabels(); renderPanel();
    if (animate) fly(new THREE.Vector3(0, 0, 0), null);
    return;
  }
  if (selected === "me") {
    const known = new Set(nodes.map(n => n.a.bssid));
    const list = data.devices.filter(d => !known.has(d.bssid));
    const o = meObj.core.position.clone();
    expand(o, list, s => radius(s) * 0.55, animate);
    if (animate) fly(o, 70);
  } else {
    const n = selected;
    expand(n.pos, n.clients, s => 2.5 + sigT(s) * 16, animate);
    // wiązka od „Ty” do sieci
    const bg = new THREE.BufferGeometry().setFromPoints([meObj.core.position.clone(), n.pos.clone()]);
    const beam = new THREE.Line(bg, new THREE.LineDashedMaterial({ color: n.color, dashSize: 1.2, gapSize: 0.8,
                                                                     transparent: true, opacity: 0.7 }));
    beam.computeLineDistances(); expGroup.add(beam);
    const mid = n.pos.clone().multiplyScalar(0.5);
    expGroup.add(label(dbm(n.sig), "m3d-beam", mid));
    if (animate) fly(n.pos, 30 + n.clients.length * 0.6);
  }
  applyLabels();
  renderPanel();
}

function fly(target, dist) {
  const dir = camera.position.clone().sub(controls.target).normalize();
  if (dist === null) dist = 155;
  if (dir.y < 0.35) { dir.y = 0.35; dir.normalize(); }
  tween = { t0: performance.now(), dur: 1000,
            fromT: controls.target.clone(), toT: target.clone(),
            fromP: camera.position.clone(), toP: target.clone().add(dir.multiplyScalar(dist)) };
}

// ---- wskazywanie ----
function bindPointer() {
  const dom = labels.domElement;
  let down = null;
  dom.addEventListener("pointerdown", e => { down = [e.clientX, e.clientY]; });
  dom.addEventListener("pointerup", e => {
    if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 6) return;
    const hit = pick(e);
    if (!hit) { if (selected) select(null); return; }
    const u = hit.userData;
    if (u.kind === "ap") select(u.node);
    else if (u.kind === "me") select("me");
    else if (u.kind === "client") focusClient(u.d);
  });
  dom.addEventListener("pointermove", e => {
    if (e.buttons) return;
    const hit = pick(e);
    setHover(hit ? hit.userData : null);
  });
  dom.addEventListener("pointerleave", () => setHover(null));
}

function pick(e) {
  const r = renderer.domElement.getBoundingClientRect();
  mouse.set((e.clientX - r.left) / r.width * 2 - 1, -(e.clientY - r.top) / r.height * 2 + 1);
  ray.setFromCamera(mouse, camera);
  const hits = ray.intersectObjects(pickables, false);
  // klient leży „na” swojej sieci — wygrywa mniejszy obiekt
  return (hits.find(h => h.object.userData.kind === "client") || hits[0] || {}).object || null;
}

function setHover(u) {
  hovered = u;
  labels.domElement.style.cursor = u ? "pointer" : "grab";
  const tip = hoverLabel.element;
  if (!u) { hoverLabel.visible = false; return; }
  tip.replaceChildren();
  if (u.kind === "ap") {
    const a = u.node.a;
    tip.append(el("b", "", a.ssid || "(ukryta sieć)"),
               el("div", "", `${dbm(u.node.sig)} · kanał ${a.channel ?? "?"} · ${a.security || "?"}`),
               el("div", "", `${u.node.clients.length} klientów · klik: rozwiń`));
    hoverLabel.position.copy(u.node.pos).add(new THREE.Vector3(0, -u.node.size * 1.6 - 1.5, 0));
  } else if (u.kind === "me") {
    tip.append(el("b", "", "Ty (Raspberry Pi)"), el("div", "", "klik: urządzenia bez rozpoznanej sieci"));
    hoverLabel.position.set(0, -2, 0);
  } else {
    const d = u.d;
    tip.append(el("b", "", clientName(d)), el("div", "", d.mac),
               el("div", "", `${dbm(devSignal(d))} · ${d.now ? "jest teraz" : "ostatnio " + ago(d.last)}`));
    hoverLabel.position.copy(u.end).add(new THREE.Vector3(0, -1.6, 0));
  }
  hoverLabel.visible = true;
}

function focusClient(d) {
  highlight = d.mac;
  for (const o of expGroup.children) {
    if (o.userData.kind !== "client") continue;
    const on = o.userData.d.mac === d.mac;
    o.userData.lab.visible = on || expGroup.children.filter(c => c.userData.kind === "client").length <= 24;
    o.userData.lab.element.classList.toggle("sel", on);
  }
  ui.panel.querySelectorAll("[data-mac]").forEach(r => r.classList.toggle("sel", r.dataset.mac === d.mac));
  const row = ui.panel.querySelector(`[data-mac="${CSS.escape(d.mac)}"]`);
  if (row) row.scrollIntoView({ block: "nearest" });
}

// ---- HUD ----
function buildHud() {
  const hud = el("div", "m3d-hud");
  const tl = el("div", "m3d-box m3d-tl");
  tl.append(el("div", "m3d-title", "WI-FI // RADAR"));
  ui.stats = el("div", "m3d-stats"); tl.append(ui.stats);
  ui.fps = el("span", "m3d-fps"); tl.querySelector(".m3d-title").append(ui.fps);
  const leg = el("div", "m3d-legend");
  [["c24", "2.4 GHz"], ["c5", "5 GHz"], ["open", "otwarta"], ["now", "klient teraz"], ["past", "klient wcześniej"]]
    .forEach(([c, t]) => { const i = el("span", "lg " + c); i.append(el("i"), document.createTextNode(t)); leg.append(i); });
  tl.append(leg);

  const tr = el("div", "m3d-box m3d-tr");
  const row = (name, ...kids) => { const r = el("div", "m3d-row"); r.append(el("span", "k", name), ...kids); tr.append(r); return r; };
  const seg = (key, choices, after) => {
    const w = el("span", "seg");
    choices.forEach(([v, t]) => {
      const b = el("button", opts[key] === v ? "on" : "", t);
      b.onclick = () => { opts[key] = v; saveOpts(); w.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); after(); };
      w.append(b);
    });
    return w;
  };
  row("okres", seg("days", [["1", "24 h"], ["7", "7 d"], ["30", "30 d"], ["all", "całość"]], load));
  row("sygnał", seg("sig", [["max", "najlepszy"], ["avg", "średni"]], rebuild));
  const range = el("input"); range.type = "range"; range.min = -95; range.max = -40; range.step = 5; range.value = opts.minSig;
  const rv = el("span", "v", opts.minSig + " dBm");
  range.oninput = () => { opts.minSig = +range.value; rv.textContent = range.value + " dBm"; rebuild(); };
  row("min.", range, rv);
  row("etykiety", seg("labels", [["strong", "silne"], ["all", "wszystkie"], ["none", "brak"]], applyLabels));
  const tog = (key, text, after) => {
    const b = el("button", opts[key] ? "on" : "", text);
    b.onclick = () => { opts[key] = !opts[key]; saveOpts(); b.classList.toggle("on", opts[key]); after && after(); };
    return b;
  };
  const r2 = el("div", "m3d-row btns");
  r2.append(tog("onlyClients", "tylko z klientami", rebuild), tog("spin", "obrót"), tog("bloom", "poświata"));
  tr.append(r2);
  const r3 = el("div", "m3d-row btns");
  const reset = el("button", "", "reset widoku");
  reset.onclick = () => { select(null, false); tween = null; fly(new THREE.Vector3(), 155); };
  const full = el("button", "", "pełny ekran");
  full.onclick = () => document.fullscreenElement ? document.exitFullscreen() : root.requestFullscreen();
  r3.append(reset, full); tr.append(r3);

  ui.panel = el("div", "m3d-box m3d-panel");
  ui.hint = el("div", "m3d-hint", "LPM: obrót · PPM / 2 palce: przesuw · kółko: zoom · klik: rozwiń sieć · klik w środek: urządzenia bez sieci");
  hud.append(tl, tr, ui.panel, ui.hint);
  root.append(hud);
}

function renderStats() {
  if (!data) { ui.stats.textContent = "ładowanie…"; return; }
  const clients = data.devices.filter(d => d.bssid).length;
  const now = data.devices.filter(d => d.now).length;
  ui.stats.replaceChildren(
    el("div", "", `${data._shown} sieci na mapie` + (data._noSig ? ` (+${data._noSig} bez sygnału)` : "")),
    el("div", "", `${data.devices.length} urządzeń · ${clients} w sieciach · ${now} teraz`));
}

function info(k, v) { const r = el("div", "kv"); r.append(el("span", "k", k), el("span", "v", v)); return r; }

function renderPanel() {
  const p = ui.panel;
  p.replaceChildren();
  if (!selected) { p.classList.remove("open"); return; }
  p.classList.add("open");
  let list;
  const close = el("button", "x", "×"); close.onclick = () => select(null);
  if (selected === "me") {
    p.append(close, el("div", "m3d-title", "TY · RASPBERRY PI"),
             el("div", "m3d-sub", "Urządzenia bez rozpoznanej sieci (szukają sieci albo ich sieć jest poza mapą). Odległość = sygnał."));
    const known = new Set(nodes.map(n => n.a.bssid));
    list = data.devices.filter(d => !known.has(d.bssid));
  } else {
    const a = selected.a;
    p.append(close, el("div", "m3d-title", a.ssid || "(ukryta sieć)"),
             info("BSSID", a.bssid), info("producent", a.vendor || "—"),
             info("kanał", (a.channel ?? "?") + (a.channel > 14 ? " · 5 GHz" : " · 2.4 GHz")),
             info("zabezp.", a.security || "—"),
             info("sygnał", `śr. ${dbm(a.signal)} · najl. ${dbm(a.signal_max)}`),
             info("widziana", `${ago(a.last_seen)} · ${a.hours} h nasłuchu`));
    list = selected.clients;
  }
  const what = selected === "me" ? "Urządzenia" : "Klienci";
  p.append(el("div", "m3d-sub", list.length ? `${what}: ${list.length}` : "Brak w tym okresie."));
  const box = el("div", "m3d-list");
  [...list].sort((x, y) => (y.now - x.now) || ((devSignal(y) ?? -999) - (devSignal(x) ?? -999))).forEach(d => {
    const r = el("div", "cl" + (d.now ? " now" : ""));
    r.dataset.mac = d.mac;
    const left = el("div", "n");
    left.append(el("b", "", clientName(d)), el("span", "", d.mac));
    r.append(el("i"), left, el("div", "s", dbm(devSignal(d))));
    r.title = d.now ? "jest teraz" : "ostatnio " + ago(d.last);
    r.onclick = () => focusClient(d);
    box.append(r);
  });
  p.append(box);
}

// ---- dane ----
async function load() {
  clearTimeout(reloadTimer);
  const days = opts.days;
  try {
    const r = await fetch("/api/history?days=" + days, { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    if (days !== opts.days) return;
    data = d;
    rebuild();
  } catch (e) {
    ui.stats.textContent = "Nie udało się pobrać historii.";
  }
  if (visible) reloadTimer = setTimeout(load, REFRESH_MS);
}

// ---- pętla ----
function resize() {
  const w = root.clientWidth, h = root.clientHeight;
  if (!w || !h) return;
  camera.aspect = w / h; camera.updateProjectionMatrix();
  renderer.setSize(w, h); composer.setSize(w, h); labels.setSize(w, h);
}

function frame(t) {
  raf = requestAnimationFrame(frame);
  if (lastT && t - lastT < 1000 / FPS_CAP - 3) return;
  const dt = Math.min(0.1, (t - (lastT || t)) / 1000); lastT = t;
  fpsN++;
  if (t - fpsT >= 1000) { ui.fps.textContent = Math.round(fpsN * 1000 / (t - fpsT)) + " fps"; fpsN = 0; fpsT = t; }
  const sec = t / 1000;

  if (tween) {
    const k = ease(Math.min(1, (t - tween.t0) / tween.dur));
    controls.target.lerpVectors(tween.fromT, tween.toT, k);
    camera.position.lerpVectors(tween.fromP, tween.toP, k);
    if (k >= 1) tween = null;
  }
  controls.autoRotate = opts.spin && !tween;
  controls.update();

  meObj.sweep.rotation.z -= dt * 0.9;
  meObj.rings.forEach((r, i) => { r.rotation.z += dt * (0.6 + i * 0.35) * (i % 2 ? -1 : 1); r.rotation.y += dt * 0.2 * (i - 1); });
  meObj.core.scale.setScalar(1 + Math.sin(sec * 3) * 0.06);
  const ph = (sec % 4) / 4;
  meObj.pulse.scale.setScalar(2 + ph * R_MAX);
  meObj.pulse.material.opacity = 0.3 * (1 - ph) * (1 - ph);

  for (const n of nodes) {
    n.shell.rotation.y += dt * n.spin; n.shell.rotation.x += dt * n.spin * 0.5;
    const hov = hovered && hovered.node === n, sel = selected === n;
    n.core.scale.setScalar(n.size * 0.55 * (sel ? 1.25 + Math.sin(sec * 4) * 0.1 : hov ? 1.2 : 1));
  }

  const now = performance.now();
  expandAnim = expandAnim.filter(a => {
    const k = ease(clamp((now - a.t0) / a.dur, 0, 1));
    const p = a.origin.clone().lerp(a.end, k);
    a.m.position.copy(p);
    a.line.geometry.attributes.position.setXYZ(1, p.x, p.y, p.z);
    a.line.geometry.attributes.position.needsUpdate = true;
    return k < 1;
  });
  for (const o of expGroup.children) {
    if (o.userData.kind !== "client") continue;
    o.rotation.y += dt * 1.2;
    const hi = highlight === o.userData.d.mac || (hovered && hovered.d === o.userData.d);
    o.scale.setScalar((o.userData.d.now ? 0.55 : 0.42) * (hi ? 1.9 + Math.sin(sec * 6) * 0.25 : 1));
  }

  if (opts.bloom) composer.render(); else renderer.render(scene, camera);
  labels.render(scene, camera);
}

function start() { if (!raf) { lastT = 0; raf = requestAnimationFrame(frame); } }
function stop() { cancelAnimationFrame(raf); raf = 0; }

// ---- API dla panelu ----
export function show(container) {
  if (!built) build(container);
  visible = true;
  resize();
  start();
  load();
}

export function hide() {
  visible = false;
  stop();
  clearTimeout(reloadTimer);
}

// ---- wygląd ----
function injectStyle() {
  if (document.getElementById("m3d-style")) return;
  const s = document.createElement("style");
  s.id = "m3d-style";
  s.textContent = `
  .m3d { position:relative; width:100%; height:100%; overflow:hidden; background:#01040a;
         font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; color:#bae6fd; }
  .m3d canvas { display:block; }
  .m3d::after { content:""; position:absolute; inset:0; pointer-events:none;
    background:repeating-linear-gradient(0deg, rgba(125,211,252,.035) 0 1px, transparent 1px 3px),
               radial-gradient(ellipse at center, transparent 55%, rgba(0,0,0,.55)); }
  .m3d-labels { position:absolute; inset:0; cursor:grab; touch-action:none; }
  .m3d-labels > div { pointer-events:none; }
  .m3d-ap { font-size:11px; color:#e0f2fe; text-shadow:0 0 6px #0ea5e9, 0 0 2px #000; white-space:nowrap;
            letter-spacing:.04em; opacity:.85; }
  .m3d-ap.sel { font-size:14px; color:#fff; opacity:1; font-weight:600; }
  .m3d-ring { font-size:10px; color:rgba(56,189,248,.55); }
  .m3d-band { font-size:13px; letter-spacing:.3em; font-weight:600; }
  .m3d-band.c24 { color:#22d3ee; text-shadow:0 0 8px #22d3ee; }
  .m3d-band.c5 { color:#a78bfa; text-shadow:0 0 8px #a78bfa; }
  .m3d-me { font-size:12px; letter-spacing:.25em; color:#e0f2fe; text-shadow:0 0 10px #38bdf8; }
  .m3d-beam { font-size:11px; color:#fff; background:rgba(2,6,23,.7); border:1px solid rgba(56,189,248,.5);
              padding:1px 6px; border-radius:3px; }
  .m3d-cl { font-size:10px; color:#cbd5e1; white-space:nowrap; text-shadow:0 0 3px #000, 0 0 3px #000; }
  .m3d-cl span { margin-left:6px; color:#64748b; }
  .m3d-cl.now { color:#bbf7d0; }
  .m3d-cl.sel { font-size:13px; color:#fff; }
  .m3d-tip { font-size:12px; background:rgba(2,6,23,.85); border:1px solid #0ea5e9; padding:6px 9px;
             border-radius:4px; color:#bae6fd; box-shadow:0 0 18px rgba(14,165,233,.35); white-space:nowrap; }
  .m3d-tip b { color:#fff; display:block; margin-bottom:2px; }
  .m3d-hud { position:absolute; inset:0; pointer-events:none; z-index:2; }
  .m3d-box { position:absolute; pointer-events:auto; background:rgba(2,8,23,.82);
             border:1px solid rgba(56,189,248,.28); padding:12px 14px; font-size:12px;
             clip-path:polygon(0 10px,10px 0,100% 0,100% calc(100% - 10px),calc(100% - 10px) 100%,0 100%); }
  .m3d-box::before { content:""; position:absolute; left:0; top:0; width:28px; height:2px; background:#38bdf8;
                     box-shadow:0 0 8px #38bdf8; }
  .m3d-tl { left:14px; top:14px; max-width:300px; }
  .m3d-tr { right:14px; top:14px; display:flex; flex-direction:column; gap:7px; }
  .m3d-title { font-size:14px; font-weight:700; letter-spacing:.22em; color:#e0f2fe;
               text-shadow:0 0 10px #0ea5e9; margin-bottom:6px; word-break:break-all; }
  .m3d-stats { color:#7dd3fc; line-height:1.6; }
  .m3d-fps { float:right; margin-left:14px; font-size:10px; font-weight:400; letter-spacing:.05em; color:#475569; text-shadow:none; }
  .m3d-legend { display:flex; flex-wrap:wrap; gap:4px 12px; margin-top:8px; color:#94a3b8; font-size:11px; }
  .m3d-legend i { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:5px; }
  .lg.c24 i { background:#22d3ee; box-shadow:0 0 6px #22d3ee; } .lg.c5 i { background:#a78bfa; box-shadow:0 0 6px #a78bfa; }
  .lg.open i { background:#fb923c; box-shadow:0 0 6px #fb923c; } .lg.now i { background:#4ade80; box-shadow:0 0 6px #4ade80; }
  .lg.past i { background:#64748b; }
  .m3d-row { display:flex; align-items:center; gap:8px; }
  .m3d-row .k { width:58px; color:#64748b; text-transform:uppercase; font-size:10px; letter-spacing:.12em; }
  .m3d-row .v { width:56px; color:#7dd3fc; }
  .m3d-row.btns { justify-content:flex-end; flex-wrap:wrap; }
  .m3d button { font:inherit; font-size:11px; background:transparent; color:#7dd3fc; border:1px solid rgba(56,189,248,.35);
                padding:3px 8px; border-radius:2px; cursor:pointer; letter-spacing:.04em; }
  .m3d button:hover { border-color:#38bdf8; color:#e0f2fe; }
  .m3d button.on { background:rgba(56,189,248,.2); border-color:#38bdf8; color:#fff; box-shadow:0 0 8px rgba(56,189,248,.35); }
  .m3d .seg { display:inline-flex; gap:3px; }
  .m3d input[type=range] { width:110px; accent-color:#38bdf8; }
  .m3d-panel { right:14px; bottom:44px; width:330px; max-height:calc(100% - 300px); min-height:160px;
               display:none; flex-direction:column; }
  .m3d-panel.open { display:flex; }
  .m3d-panel .x { position:absolute; right:8px; top:6px; border:none; font-size:18px; padding:0 6px; }
  .m3d-sub { color:#64748b; margin:8px 0 6px; line-height:1.4; }
  .m3d .kv { display:flex; gap:10px; line-height:1.65; }
  .m3d .kv .k { width:72px; color:#64748b; flex:none; } .m3d .kv .v { color:#e0f2fe; word-break:break-all; }
  .m3d-list { overflow:auto; flex:1; min-height:0; margin:0 -6px; }
  .m3d-list .cl { display:flex; align-items:center; gap:9px; padding:5px 6px; cursor:pointer; border-left:2px solid transparent; }
  .m3d-list .cl:hover, .m3d-list .cl.sel { background:rgba(56,189,248,.1); border-left-color:#38bdf8; }
  .m3d-list .cl i { width:7px; height:7px; flex:none; background:#64748b; transform:rotate(45deg); }
  .m3d-list .cl.now i { background:#4ade80; box-shadow:0 0 6px #4ade80; }
  .m3d-list .n { flex:1; min-width:0; } .m3d-list .n b { display:block; color:#e0f2fe; font-weight:500;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .m3d-list .n span { color:#475569; font-size:10px; } .m3d-list .s { color:#7dd3fc; white-space:nowrap; }
  .m3d-hint { left:50%; bottom:12px; transform:translateX(-50%); position:absolute; font-size:11px;
              color:#475569; letter-spacing:.05em; white-space:nowrap; }
  @media (max-width:760px) {
    .m3d-tl { max-width:calc(100% - 28px); padding:8px 10px; } .m3d-legend { display:none; }
    .m3d-tr { top:auto; bottom:12px; left:14px; right:14px; padding:8px 10px; }
    .m3d-panel { left:14px; right:14px; width:auto; top:110px; bottom:auto; max-height:45%; }
    .m3d-hint { display:none; }
  }`;
  document.head.appendChild(s);
}
