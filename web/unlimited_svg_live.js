// Live SVG preview for "Image to SVG (Unlimited-SVG)".
//
// The node streams decoded text over the websocket as `unlimited_svg.stream` events
// (see unlimited_svg/live_preview.py). This extension closes still-open tags, crops the gray
// DeepEncoder letterbox like the final output, and draws the partial SVG inside the node.
// SVGs are shown through an <img> element, so scripts or external references in model output
// never run or load.

const { app } = window.comfyAPI.app;
const { api } = window.comfyAPI.api;

const NODE_TYPE = "UnlimitedSVGGenerate";
const EVENT = "unlimited_svg.stream";
const SETTING_ID = "UnlimitedSVG.LivePreview";
export const PREVIEW_SETTING_EVENT = "unlimited-svg-live-preview-changed";
const PREVIEW_MIN_HEIGHT = 200;
const SVG_NS = "http://www.w3.org/2000/svg";
const TAG_RE = /<!--[^]*?-->|<!\[CDATA\[[^]*?\]\]>|<(\/?)([\p{L}_][\p{L}\p{N}\p{M}_.:-]*)(?:[^<>"']|"[^"]*"|'[^']*')*?>/gu;
const SVG_OPEN_RE = /<((?:[\p{L}_][\p{L}\p{N}\p{M}_.-]*:)?svg)(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>/u;

// Associate a run with the actual node instance, since other workflows can reuse its ID.
const streams = new Map();
const visibleViews = new Set();

export function previewEnabled() {
    const value = app.extensionManager?.setting?.get?.(SETTING_ID) ?? app.ui?.settings?.getSettingValue?.(SETTING_ID);
    return value !== false;
}

function previewText(en, zh) {
    const locale = app.extensionManager?.setting?.get?.("Comfy.Locale") || document.documentElement.lang || navigator.language;
    return String(locale).toLowerCase().startsWith("zh") ? zh : en;
}

// Cut the text to a parseable SVG: from `<svg` to the last complete tag, plus closing tags for
// every element still open. Mirrors svg_utils._repair_svg_xml closely enough for a preview.
export function closePartialSvg(text) {
    const start = text.search(SVG_OPEN_RE);
    if (start < 0) return null;
    const fragment = text.slice(start);
    const stack = [];
    let end = 0;
    TAG_RE.lastIndex = 0;
    for (let m = TAG_RE.exec(fragment); m !== null; m = TAG_RE.exec(fragment)) {
        if (fragment.slice(end, m.index).includes("<")) break;
        const [markup, closing, name] = m;
        end = TAG_RE.lastIndex;
        if (!name) continue;
        if (closing) {
            const at = stack.lastIndexOf(name);
            if (at >= 0) stack.length = at;
        } else if (!markup.endsWith("/>")) {
            stack.push(name);
        }
        if (!stack.length) break;
    }
    if (!end) return null;
    let closed = fragment.slice(0, end);
    for (let i = stack.length - 1; i >= 0; i--) closed += `</${stack[i]}>`;
    return closed;
}

function withNamespaces(svgText) {
    const open = svgText.match(SVG_OPEN_RE);
    if (!open) return svgText;
    let tag = open[0];
    const start = open[1].length + 1;
    if (open[1] === "svg" && !/\sxmlns\s*=/.test(tag)) tag = tag.slice(0, start) + ` xmlns="${SVG_NS}"` + tag.slice(start);
    if (/\bxlink:/.test(svgText) && !/\sxmlns:xlink\s*=/.test(tag)) {
        tag = tag.slice(0, start) + ' xmlns:xlink="http://www.w3.org/1999/xlink"' + tag.slice(start);
    }
    return tag + svgText.slice(open.index + open[0].length);
}

function parseLength(value, fallback) {
    const n = parseFloat(value ?? "");
    return Number.isFinite(n) ? n : fallback;
}

// Fit the viewBox to the source image using the same geometry as the final node output.
export function cropLetterbox(svgText, padBox) {
    const doc = new DOMParser().parseFromString(withNamespaces(svgText), "image/svg+xml");
    if (doc.getElementsByTagName("parsererror").length) return null;
    const root = doc.documentElement;
    const canvas = padBox?.canvas_size ?? 2048;
    const vb = (root.getAttribute("viewBox") ?? "").trim().split(/[\s,]+/).map(Number);
    const [vx, vy, vw, vh] = vb.length === 4 && vb.every(Number.isFinite) && vb[2] > 0 && vb[3] > 0
        ? vb
        : [0, 0, parseLength(root.getAttribute("width"), canvas), parseLength(root.getAttribute("height"), canvas)];

    if (padBox) {
        const sx = vw / canvas;
        const sy = vh / canvas;
        root.setAttribute("viewBox", `${vx + padBox.x * sx} ${vy + padBox.y * sy} ${padBox.width * sx} ${padBox.height * sy}`);
        root.setAttribute("width", String(padBox.orig_width));
        root.setAttribute("height", String(padBox.orig_height));
    }
    return new XMLSerializer().serializeToString(doc);
}

function findNode(executionId, graph) {
    // Execution ids look like "12" or, inside subgraphs, "5:12".
    const parts = String(executionId).split(":");
    let node = null;
    for (const part of parts) {
        node = graph?.getNodeById?.(Number(part)) ?? graph?.getNodeById?.(part) ?? null;
        if (!node) return null;
        graph = node.subgraph ?? graph;
    }
    return node?.comfyClass === NODE_TYPE ? node : null;
}

function ensureView(node) {
    if (node.__unlimitedSvgLive) return node.__unlimitedSvgLive;

    const container = document.createElement("div");
    container.style.cssText =
        "position:relative;width:100%;height:100%;display:none;border-radius:6px;overflow:hidden;"
        + "background:#fff;box-sizing:border-box;";
    const img = document.createElement("img");
    img.alt = previewText("Live SVG preview", "SVG 实时预览");
    img.draggable = false;
    img.style.cssText = "width:100%;height:100%;object-fit:contain;display:block;";
    const status = document.createElement("div");
    status.style.cssText =
        "position:absolute;left:6px;bottom:6px;padding:2px 6px;border-radius:4px;font:11px sans-serif;"
        + "color:#fff;background:rgba(0,0,0,0.6);pointer-events:none;";
    container.append(img, status);

    const view = { node, container, img, status, url: null, visible: false, pending: null, frame: 0 };
    view.widget = node.addDOMWidget("live_svg_preview", "live_svg_preview", container, {
        serialize: false,
        hideOnZoom: false,
        getMinHeight: () => (view.visible ? PREVIEW_MIN_HEIGHT : 0),
        getMaxHeight: () => (view.visible ? undefined : 0),
    });
    const previousRemoved = node.onRemoved;
    node.onRemoved = function (...args) {
        hideView(view);
        streams.delete(view.run);
        delete node.__unlimitedSvgLive;
        return previousRemoved?.apply(this, args);
    };
    node.__unlimitedSvgLive = view;
    return view;
}

function show(node, view) {
    if (view.visible) return;
    view.visible = true;
    visibleViews.add(view);
    view.container.style.display = "block";
    const size = node.computeSize();
    view.originalHeight = node.size[1];
    view.shownHeight = Math.max(node.size[1], size[1]);
    node.setSize([Math.max(node.size[0], size[0]), view.shownHeight]);
    node.setDirtyCanvas?.(true, true);
    app.graph?.setDirtyCanvas?.(true, true);
}

function draw(view, svgText) {
    const url = URL.createObjectURL(new Blob([svgText], { type: "image/svg+xml" }));
    const old = view.url;
    view.url = url;
    view.img.src = url;
    if (old) URL.revokeObjectURL(old);
}

function clearView(view) {
    if (view.frame) cancelAnimationFrame(view.frame);
    view.frame = 0;
    view.pending = null;
    view.img.removeAttribute("src");
    if (view.url) URL.revokeObjectURL(view.url);
    view.url = null;
}

function hideView(view) {
    clearView(view);
    if (!view.visible) return;
    view.visible = false;
    visibleViews.delete(view);
    view.container.style.display = "none";
    const node = view.node;
    if (node.size[1] === view.shownHeight) node.setSize([node.size[0], view.originalHeight]);
    node.setDirtyCanvas?.(true, true);
}

// Coalesce redraws to one per animation frame.
function scheduleDraw(view, makeSvg) {
    view.pending = makeSvg;
    if (view.frame) return;
    view.frame = requestAnimationFrame(() => {
        view.frame = 0;
        const make = view.pending;
        view.pending = null;
        const svg = make?.();
        if (svg) draw(view, svg);
    });
}

function onStream(event) {
    const msg = event.detail;
    if (!msg?.run) return;
    let state = streams.get(msg.run);
    if (!state) {
        if (msg.kind !== "start" && msg.kind !== "done") return;
        const graph = app.rootGraph ?? app.graph;
        if (!msg.workflow_id || graph?.id !== msg.workflow_id) return;
        const node = findNode(msg.display_node ?? msg.node, graph) ?? findNode(msg.node, graph);
        if (!node) return;
        const view = ensureView(node);
        if (msg.kind === "done" && view.run) return;
        if (view.run) streams.delete(view.run);
        view.run = msg.run;
        state = { text: msg.prefix ?? "", padBox: msg.pad_box, tokens: 0, broken: false, view };
        if (msg.kind === "start") streams.set(msg.run, state);
    }
    const {view} = state;
    const node = view.node;
    const enabled = previewEnabled();

    if (msg.kind === "start") {
        clearView(view);
        if (enabled) {
            show(node, view);
            view.status.textContent = previewText("Waiting for the first tokens…", "正在等待生成…");
        }
        return;
    }
    if (msg.kind === "take") {
        state.text = msg.prefix;
        state.broken = false;
    } else if (msg.kind === "delta") {
        if (state.broken || msg.offset !== [...state.text].length) {
            state.broken = true; // joined mid-run (e.g. page reload); wait for the final SVG
            return;
        }
        state.text += msg.text;
        state.tokens = msg.tokens;
        if (!enabled) return;
        show(node, view);
        const count = state.tokens.toLocaleString();
        view.status.textContent = previewText(`${count} tokens`, `${count} 个令牌`) + ` · ${msg.tokens_per_second ?? 0} tok/s`;
        const { text, padBox } = state;
        scheduleDraw(view, () => {
            const closed = closePartialSvg(text);
            return closed ? cropLetterbox(closed, padBox) : null;
        });
    } else if (msg.kind === "done") {
        streams.delete(msg.run);
        view.run = undefined;
        if (!enabled) return;
        show(node, view);
        if (msg.svg) {
            scheduleDraw(view, () => withNamespaces(msg.svg));
            const count = msg.tokens.toLocaleString();
            view.status.textContent = previewText(`${count} tokens · SVG ready`, `${count} 个令牌 · SVG 已生成`);
        } else {
            clearView(view);
            view.status.textContent = msg.stopped_reason === "cancelled" ? previewText("Stopped", "已停止") : previewText("No SVG produced", "未生成 SVG");
        }
    }
}

app.registerExtension({
    name: "UnlimitedSVG.LivePreview",
    settings: [
        {
            id: SETTING_ID,
            name: "Show live SVG previews on nodes and in the workbench",
            category: ["Unlimited-SVG", "Live preview", "Enabled"],
            type: "boolean",
            defaultValue: true,
            onChange(enabled) {
                if (!enabled) for (const view of visibleViews) hideView(view);
                document.dispatchEvent(new Event(PREVIEW_SETTING_EVENT));
            },
        },
    ],
    setup() {
        api.addEventListener(EVENT, onStream);
    },
    nodeCreated(node) {
        if (node.comfyClass === NODE_TYPE) ensureView(node);
    },
});
