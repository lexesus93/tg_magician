import SwiftUI
import WebKit

final class KBGraphStore: ObservableObject {
    @Published var json: String = ""
    @Published var isLoading: Bool = false
    @Published var error: String?
    @Published var flowName: String?
}

struct KBGraphWindowView: View {
    @ObservedObject var store: KBGraphStore
    let onRefresh: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(store.flowName.map { "KB Graph — \($0)" } ?? "KB Graph")
                    .font(.headline)
                Spacer()
                if store.isLoading {
                    ProgressView().controlSize(.small)
                    Text("Обновляю…")
                        .font(.caption)
                        .foregroundColor(.secondary)
                }
                Button("Обновить") { onRefresh() }
            }
            .padding(10)
            Divider()
            if let err = store.error, !err.isEmpty {
                Text(err)
                    .foregroundColor(.red)
                    .padding(12)
            }
            KBGraphWebView(json: store.json)
        }
        .frame(minWidth: 900, minHeight: 600)
    }
}

struct KBGraphWebView: NSViewRepresentable {
    let json: String

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    func makeNSView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        let view = WKWebView(frame: .zero, configuration: cfg)
        view.navigationDelegate = context.coordinator
        view.setValue(false, forKey: "drawsBackground")
        view.loadHTMLString(Self.html, baseURL: nil)
        return view
    }

    func updateNSView(_ nsView: WKWebView, context: Context) {
        guard !json.isEmpty else { return }
        let b64 = Data(json.utf8).base64EncodedString()
        if context.coordinator.isReady {
            nsView.evaluateJavaScript("window.renderGraphFromBase64('\(b64)')", completionHandler: nil)
        } else {
            context.coordinator.pendingBase64 = b64
        }
    }

    final class Coordinator: NSObject, WKNavigationDelegate {
        var isReady: Bool = false
        var pendingBase64: String?

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            isReady = true
            if let b64 = pendingBase64 {
                webView.evaluateJavaScript("window.renderGraphFromBase64('\(b64)')", completionHandler: nil)
                pendingBase64 = nil
            }
        }
    }

    private static let html = """
    <!DOCTYPE html>
    <html>
      <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <script>
          function loadScript(url, onload, onerror) {
            const s = document.createElement('script');
            s.src = url;
            s.async = true;
            s.onload = onload;
            s.onerror = onerror;
            document.head.appendChild(s);
          }
          function loadVis(remaining, onDone) {
            if (!remaining.length) {
              const el = document.getElementById('graph');
              if (el) {
                el.textContent = 'Не удалось загрузить vis-network (нет сети или блок).';
              }
              return;
            }
            const [head, ...tail] = remaining;
            loadScript(head, onDone, () => loadVis(tail, onDone));
          }
        </script>
        <style>
          :root { color-scheme: dark; }
          html, body, #graph { width: 100%; height: 100%; margin: 0; padding: 0; background: #1e1e1e; color: #eee; }
          body { font-family: -apple-system, "SF Pro Text", "Helvetica Neue", "Arial", "Noto Sans", "DejaVu Sans", sans-serif; }
          #toolbar {
            position: absolute;
            top: 8px;
            left: 8px;
            z-index: 10;
            background: rgba(30, 30, 30, 0.9);
            border: 1px solid #333;
            border-radius: 6px;
            padding: 6px 8px;
            font-size: 12px;
            display: flex;
            gap: 8px;
            align-items: center;
            flex-wrap: wrap;
          }
          #toolbar button {
            background: #2b2b2b;
            color: #eee;
            border: 1px solid #444;
            border-radius: 4px;
            padding: 4px 6px;
            cursor: pointer;
          }
          #toolbar button:disabled { opacity: 0.5; cursor: default; }
          #toolbar label { display: inline-flex; align-items: center; gap: 4px; }
          #stats {
            position: absolute;
            top: 8px;
            right: 8px;
            z-index: 10;
            background: rgba(30, 30, 30, 0.9);
            border: 1px solid #333;
            border-radius: 6px;
            padding: 6px 8px;
            font-size: 12px;
            color: #eee;
          }
          #tooltip {
            position: absolute;
            left: 12px;
            right: 12px;
            bottom: 12px;
            z-index: 10;
            background: rgba(30, 30, 30, 0.95);
            border: 1px solid #333;
            border-radius: 6px;
            padding: 8px 10px;
            font-size: 12px;
            color: #eee;
            white-space: pre-wrap;
            max-height: 40%;
            overflow: auto;
            display: none;
          }
        </style>
      </head>
      <body>
        <div id="toolbar">
          <button id="zoomIn">+</button>
          <button id="zoomOut">-</button>
          <button id="collapseSelected" disabled>Свернуть</button>
          <button id="collapseAll">Свернуть все</button>
          <label><input type="checkbox" id="filterThreads" checked>thread</label>
          <label><input type="checkbox" id="filterMsgGroup" checked>messages</label>
          <label><input type="checkbox" id="filterKbSummary" checked>kb_summary</label>
          <label><input type="checkbox" id="filterKbFact" checked>kb_fact</label>
          <label><input type="checkbox" id="filterKbQa" checked>kb_qa</label>
          <label><input type="checkbox" id="filterMsg" checked>message</label>
        </div>
        <div id="stats">summary: 0 · qa: 0 · fact: 0 · message: 0</div>
        <div id="graph"></div>
        <div id="tooltip"></div>
        <script>
          const container = document.getElementById('graph');
          const statsEl = document.getElementById('stats');
          const tooltipEl = document.getElementById('tooltip');
          let network = null;
          let nodes = null;
          let edges = null;
          const expanded = new Set();
          const groupMap = new Map();
          let selectedGroupId = null;
          let pendingGraphData = null;
          let visReady = false;

          const filterState = {
            thread: true,
            message_group: true,
            kb_summary: true,
            kb_fact: true,
            kb_qa: true,
            message: true
          };

          function ensureDatasets() {
            if (!nodes) nodes = new vis.DataSet([]);
            if (!edges) edges = new vis.DataSet([]);
          }

          function buildNetwork() {
            ensureDatasets();
            const options = {
              physics: { stabilization: false },
              layout: { improvedLayout: true },
              nodes: { shape: 'dot', size: 14, font: { color: '#eee', size: 12 } },
              edges: { color: '#888', arrows: { to: { enabled: true, scaleFactor: 0.5 } } }
            };
            network = new vis.Network(container, { nodes, edges }, options);
            network.on('click', (params) => {
              if (params.nodes.length !== 1) return;
              const id = params.nodes[0];
              const node = nodes.get(id);
              showTooltip(node);
              if (!node || node.type !== 'message_group') return;
              selectedGroupId = id;
              updateCollapseButton();
              if (expanded.has(id)) {
                collapseGroup(id);
              } else {
                expandGroup(node);
              }
            });
            network.on('click', (params) => {
              if (params.nodes.length === 0) {
                hideTooltip();
              }
            });
          }

          function renderGraph(data) {
            if (!visReady) {
              pendingGraphData = data;
              return;
            }
            ensureDatasets();
            nodes.clear();
            edges.clear();
            expanded.clear();
            groupMap.clear();
            selectedGroupId = null;
            updateCollapseButton();
            (data.nodes || []).forEach(n => {
              const shape = n.type === 'message_group' ? 'box' : (n.type && n.type.startsWith('kb_') ? 'ellipse' : 'dot');
              nodes.add({ ...n, shape });
            });
            (data.edges || []).forEach(e => edges.add(e));
            if (!network) buildNetwork();
            else network.setData({ nodes, edges });
            applyFilters();
            updateStats(data.nodes || []);
          }

          function decodeBase64Utf8(b64) {
            const bin = atob(b64);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            const dec = new TextDecoder('utf-8');
            return dec.decode(bytes);
          }

          function renderGraphFromBase64(b64) {
            try {
              const data = JSON.parse(decodeBase64Utf8(b64));
              renderGraph(data);
            } catch (e) {
              console.error(e);
            }
          }

          function expandGroup(node) {
            const msgs = node.messages || [];
            const nodeIds = [];
            const edgeIds = [];
            const msgIdToNode = {};
            const maxText = 120;
            msgs.forEach(m => {
              const nid = `msg:${node.id}:${m.message_id}`;
              const label = `[${m.message_id}] ` + (m.text || '').replace(/\\n/g, ' ').slice(0, maxText);
              nodes.add({ id: nid, type: 'message', label, message_id: m.message_id, reply_to_message_id: m.reply_to_message_id });
              nodeIds.push(nid);
              msgIdToNode[m.message_id] = nid;
              const eid = `edge:${nid}:group`;
              edges.add({ id: eid, from: nid, to: node.id, type: 'msg_group', label: 'in' });
              edgeIds.push(eid);
            });
            msgs.forEach(m => {
              if (!m.reply_to_message_id) return;
              const fromId = msgIdToNode[m.message_id];
              const toId = msgIdToNode[m.reply_to_message_id];
              if (!fromId || !toId) return;
              const eid = `edge:${fromId}:reply:${toId}`;
              edges.add({ id: eid, from: fromId, to: toId, type: 'reply', label: 'reply' });
              edgeIds.push(eid);
            });
            groupMap.set(node.id, { nodeIds, edgeIds });
            expanded.add(node.id);
            updateCollapseButton();
            applyFilters();
          }

          function collapseGroup(groupId) {
            const entry = groupMap.get(groupId);
            if (!entry) return;
            entry.edgeIds.forEach(id => edges.remove(id));
            entry.nodeIds.forEach(id => nodes.remove(id));
            groupMap.delete(groupId);
            expanded.delete(groupId);
            if (selectedGroupId === groupId) {
              selectedGroupId = null;
            }
            updateCollapseButton();
          }

          function collapseAll() {
            Array.from(expanded).forEach(id => collapseGroup(id));
          }

          function updateCollapseButton() {
            const btn = document.getElementById('collapseSelected');
            btn.disabled = !(selectedGroupId && expanded.has(selectedGroupId));
          }

          function applyFilters() {
            if (!nodes) return;
            nodes.forEach(n => {
              const show = filterState[n.type] !== false;
              nodes.update({ id: n.id, hidden: !show });
            });
          }

          function updateStats(rawNodes) {
            const counts = { kb_summary: 0, kb_qa: 0, kb_fact: 0, message: 0 };
            const msgIds = new Set();
            rawNodes.forEach(n => {
              if (n.type === 'kb_summary') counts.kb_summary += 1;
              else if (n.type === 'kb_qa') counts.kb_qa += 1;
              else if (n.type === 'kb_fact') counts.kb_fact += 1;
              else if (n.type === 'message') msgIds.add(n.message_id);
              else if (n.type === 'message_group') {
                const msgs = n.messages || [];
                msgs.forEach(m => msgIds.add(m.message_id));
              }
            });
            counts.message = msgIds.size;
            statsEl.textContent = `summary: ${counts.kb_summary} · qa: ${counts.kb_qa} · fact: ${counts.kb_fact} · message: ${counts.message}`;
          }

          function showTooltip(node) {
            if (!node) return;
            let text = '';
            if (node.text) text = node.text;
            else if (node.preview) text = node.preview;
            else if (node.label) text = node.label;
            if (!text) return;
            tooltipEl.textContent = text;
            tooltipEl.style.display = 'block';
          }

          function hideTooltip() {
            tooltipEl.style.display = 'none';
          }

          function zoomBy(factor) {
            if (!network) return;
            const scale = network.getScale();
            network.moveTo({ scale: Math.max(0.1, Math.min(3.0, scale * factor)) });
          }

          window.renderGraphFromBase64 = renderGraphFromBase64;

          loadVis(
            [
              'https://unpkg.com/vis-network/standalone/umd/vis-network.min.js',
              'https://cdn.jsdelivr.net/npm/vis-network@9.1.9/standalone/umd/vis-network.min.js'
            ],
            () => {
              visReady = true;
              if (pendingGraphData) {
                const data = pendingGraphData;
                pendingGraphData = null;
                renderGraph(data);
              }
            }
          );

          document.getElementById('zoomIn').addEventListener('click', () => zoomBy(1.2));
          document.getElementById('zoomOut').addEventListener('click', () => zoomBy(1 / 1.2));
          document.getElementById('collapseSelected').addEventListener('click', () => {
            if (selectedGroupId) collapseGroup(selectedGroupId);
          });
          document.getElementById('collapseAll').addEventListener('click', () => collapseAll());

          document.getElementById('filterThreads').addEventListener('change', (e) => { filterState.thread = e.target.checked; applyFilters(); });
          document.getElementById('filterMsgGroup').addEventListener('change', (e) => { filterState.message_group = e.target.checked; applyFilters(); });
          document.getElementById('filterKbSummary').addEventListener('change', (e) => { filterState.kb_summary = e.target.checked; applyFilters(); });
          document.getElementById('filterKbFact').addEventListener('change', (e) => { filterState.kb_fact = e.target.checked; applyFilters(); });
          document.getElementById('filterKbQa').addEventListener('change', (e) => { filterState.kb_qa = e.target.checked; applyFilters(); });
          document.getElementById('filterMsg').addEventListener('change', (e) => { filterState.message = e.target.checked; applyFilters(); });
        </script>
      </body>
    </html>
    """
}
