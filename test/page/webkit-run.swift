import AppKit
import Foundation
import WebKit

// Runs a page check in Apple WebKit (the engine of every iPhone browser): loads URL at WIDTHxHEIGHT, runs the async
// JS body in FILE, prints the [what, ok, detail] rows it returns as ok/FAIL lines, and saves a PNG when asked.
// usage: swift webkit-run.swift URL WIDTHxHEIGHT FILE [PNG]
let args = CommandLine.arguments
guard args.count >= 4, let url = URL(string: args[1]), let js = try? String(contentsOfFile: args[3], encoding: .utf8) else {
    fputs("usage: swift webkit-run.swift URL WIDTHxHEIGHT FILE [PNG]\n", stderr)
    exit(2)
}
let size = args[2].split(separator: "x").compactMap { Double($0) }
guard size.count == 2 else { fputs("bad size \(args[2])\n", stderr); exit(2) }

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

final class Runner: NSObject, WKNavigationDelegate {
    let js: String, png: String?
    init(js: String, png: String?) { self.js = js; self.png = png }
    func fail(_ why: String) -> Never { print("FAIL WebKit \(why)"); exit(1) }
    func webView(_ w: WKWebView, didFail n: WKNavigation!, withError e: Error) { fail(e.localizedDescription) }
    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { fail(e.localizedDescription) }
    func webView(_ w: WKWebView, didFinish n: WKNavigation!) {
        w.callAsyncJavaScript("return JSON.stringify(await (async () => {\(js)\n})())", arguments: [:], in: nil, in: .page) { result in
            switch result {
            case .failure(let e): self.fail("\(e)")
            case .success(let value):
                guard let text = value as? String, let data = text.data(using: .utf8),
                      let rows = try? JSONSerialization.jsonObject(with: data) as? [[Any]], !rows.isEmpty else { self.fail("returned no checks") }
                var failed = false
                for row in rows {
                    let ok = (row[1] as? Bool) == true
                    if !ok { failed = true }
                    print("\(ok ? "ok  " : "FAIL") WebKit \(row[0])\(ok || row.count < 3 ? "" : " (\(row[2]))")")
                }
                guard let png = self.png else { exit(failed ? 1 : 0) }
                w.takeSnapshot(with: nil) { image, _ in
                    guard let tiff = image?.tiffRepresentation,
                          let data = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]),
                          (try? data.write(to: URL(fileURLWithPath: png))) != nil else { self.fail("took no picture") }
                    exit(failed ? 1 : 0)
                }
            }
        }
    }
}

let runner = Runner(js: js, png: args.count > 4 ? args[4] : nil)
let frame = NSRect(x: 0, y: 0, width: size[0], height: size[1])
let web = WKWebView(frame: frame)
web.navigationDelegate = runner
let window = NSWindow(contentRect: frame, styleMask: [.borderless], backing: .buffered, defer: false)
window.contentView = web
// WebKit stops animation frames and slows timers in a window that is not on screen: show it, too faint to see and deaf to clicks.
window.alphaValue = 0.01
window.ignoresMouseEvents = true
window.level = .screenSaver
let occlusion = NSSelectorFromString("_setWindowOcclusionDetectionEnabled:")
if web.responds(to: occlusion) {
    typealias Set = @convention(c) (AnyObject, Selector, Bool) -> Void
    unsafeBitCast(web.method(for: occlusion), to: Set.self)(web, occlusion, false)
}
window.orderFrontRegardless()
web.load(URLRequest(url: url))
DispatchQueue.main.asyncAfter(deadline: .now() + 60) { runner.fail("timed out after 60 s") }
app.run()
