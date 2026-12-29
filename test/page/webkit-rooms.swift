import AppKit
import Foundation
import WebKit

// Verify the Rooms popover in real Apple WebKit (same engine as iOS/macOS Safari),
// which collapses flex-basis: 0% inside auto-height max-height popovers where Blink does not.
guard CommandLine.arguments.count >= 2, let url = URL(string: CommandLine.arguments[1]) else {
    fputs("usage: swift webkit-rooms.swift <url>\n", stderr)
    exit(2)
}

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

final class RoomsCheck: NSObject, WKNavigationDelegate {
    let url: URL
    init(url: URL) { self.url = url }
    struct Case {
        let name: String
        let width: CGFloat
        let height: CGFloat
    }
    let cases = [
        Case(name: "mobile 390x844", width: 390, height: 844),
        Case(name: "mobile landscape 844x390", width: 844, height: 390),
        Case(name: "desktop 1280x800", width: 1280, height: 800),
    ]
    var idx = 0
    var failed = false
    var win: NSWindow?
    var wv: WKWebView?

    func runNext() {
        if idx >= cases.count {
            exit(failed ? 1 : 0)
        }
        let c = cases[idx]
        let rect = NSRect(x: 0, y: 0, width: c.width, height: c.height)
        let webView = WKWebView(frame: rect)
        webView.navigationDelegate = self
        let window = NSWindow(contentRect: rect, styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = webView
        self.win = window
        self.wv = webView
        webView.load(URLRequest(url: url))
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        print("FAIL WebKit navigation failed: \(error.localizedDescription)")
        exit(1)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        print("FAIL WebKit provisional navigation failed: \(error.localizedDescription)")
        exit(1)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        waitForRooms(webView, tries: 25)
    }

    func waitForRooms(_ webView: WKWebView, tries: Int) {
        let probe = """
        (() => {
          const btns = [...document.querySelectorAll('#rooms-menu .room-btn[data-room]')];
          if (!btns.length) return JSON.stringify({ ready: false });
          const menu = document.getElementById('rooms-menu');
          if (!menu.matches(':popover-open')) document.getElementById('rooms-trigger').click();
          const sr = menu.querySelector('.rooms-scroll').getBoundingClientRect();
          const mr = menu.getBoundingClientRect();
          const visible = btns.filter((b) => {
            const r = b.getBoundingClientRect();
            return r.height >= 28 && r.bottom > sr.top && r.top < sr.bottom;
          }).length;
          render(false);
          const afterBtns = [...document.querySelectorAll('#rooms-menu .room-btn[data-room]')];
          const stableNodes = afterBtns.length === btns.length && btns.every((b, i) => b === afterBtns[i]);
          const head = menu.querySelector('.rooms-sheet-head');
          const headVisible = getComputedStyle(head).display !== 'none';
          const ir = document.getElementById('rooms-search').getBoundingClientRect();
          const dr = document.getElementById('rooms-close').getBoundingClientRect();
          const headerOk = !headVisible || (head.textContent.trim() === 'Done' && Math.abs(ir.top - dr.top) <= 2 && dr.left - ir.right >= 16 && ir.height >= 44 && dr.height >= 44);
          const lr = document.querySelector('.layout').getBoundingClientRect();
          return JSON.stringify({
            ready: true,
            open: menu.matches(':popover-open'),
            total: btns.length,
            visible,
            stableNodes,
            headerOk,
            scrollHeight: Math.round(sr.height),
            menuHeight: Math.round(mr.height),
            menuTop: Math.round(mr.top),
            menuBottom: Math.round(mr.bottom),
            layoutHeight: Math.round(lr.height),
            overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
            vh: window.innerHeight
          });
        })()
        """
        webView.evaluateJavaScript(probe) { res, err in
            if let err = err {
                print("FAIL WebKit JS error: \(err.localizedDescription)")
                self.failed = true
                self.idx += 1
                self.runNext()
                return
            }
            guard let s = res as? String,
                  let data = s.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                print("FAIL WebKit returned unexpected result")
                self.failed = true
                self.idx += 1
                self.runNext()
                return
            }
            if (obj["ready"] as? Bool) != true {
                if tries > 0 {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) {
                        self.waitForRooms(webView, tries: tries - 1)
                    }
                    return
                }
                print("FAIL WebKit \(self.cases[self.idx].name): rooms never rendered")
                self.failed = true
                self.idx += 1
                self.runNext()
                return
            }
            let open = (obj["open"] as? Bool) == true
            let total = (obj["total"] as? Int) ?? 0
            let visible = (obj["visible"] as? Int) ?? 0
            let stableNodes = (obj["stableNodes"] as? Bool) == true
            let headerOk = (obj["headerOk"] as? Bool) == true
            let sh = (obj["scrollHeight"] as? Int) ?? 0
            let mt = (obj["menuTop"] as? Int) ?? -1
            let mb = (obj["menuBottom"] as? Int) ?? 99999
            let lh = (obj["layoutHeight"] as? Int) ?? 0
            let ox = (obj["overflowX"] as? Bool) == true
            let vh = (obj["vh"] as? Int) ?? 0
            let ok = open && total > 0 && sh >= 44 && visible > 0 && stableNodes && headerOk && mt >= 0 && mb <= vh + 2 && abs(lh - vh) <= 2 && !ox
            let c = self.cases[self.idx]
            print("\(ok ? "ok  " : "FAIL") WebKit \(c.name) Rooms list visible & stable (total=\(total), visible=\(visible), stable=\(stableNodes), headerOk=\(headerOk), scrollHeight=\(sh), menu=\(mt)..\(mb)/\(vh), layoutH=\(lh), overflowX=\(ox))")
            if !ok { self.failed = true }
            self.idx += 1
            self.runNext()
        }
    }
}

let checker = RoomsCheck(url: url)
DispatchQueue.main.async { checker.runNext() }
app.run()
