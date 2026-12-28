import AppKit
import ApplicationServices

// Shared hardware requires explicit foreground mode.
var model = [CChar](repeating: 0, count: 256)
var size = model.count
guard sysctlbyname("hw.model", &model, &size, nil, 0) == 0,
  String(cString: model).hasPrefix("VirtualMac") || (String(cString: model).hasPrefix("Mac") && ProcessInfo.processInfo.environment["LIVESTAGE_FOREGROUND"] == "1") else {
  FileHandle.standardError.write(Data("Requires a dedicated macOS VM\n".utf8))
  exit(78)
}

guard
  let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.openai.sky.dive")
    .first
else { exit(2) }
let root = AXUIElementCreateApplication(app.processIdentifier)
func attr(_ u: AXUIElement, _ k: String) -> CFTypeRef? {
  var v: CFTypeRef?
  AXUIElementCopyAttributeValue(u, k as CFString, &v)
  return v
}
func fail(_ reason: String) -> Never {
  FileHandle.standardError.write(Data((reason + "\n").utf8))
  exit(1)
}
guard AXIsProcessTrusted() else { fail("Accessibility permission required") }
func controls(_ u: AXUIElement, _ depth: Int = 0) -> [AXUIElement] {
  guard depth < 12 else { return [] }
  return [u] + (attr(u, "AXChildren") as? [AXUIElement] ?? []).flatMap { controls($0, depth + 1) }
}
func launcher() -> [AXUIElement] {
  let windows = attr(root, "AXWindows") as? [AXUIElement] ?? []
  guard let w = windows.first(where: { attr($0, "AXTitle") as? String == "Skydive Launcher" })
  else { return [] }
  return controls(w)
}
func find(_ label: String) -> AXUIElement? {
  launcher().first(where: { attr($0, "AXDescription") as? String == label })
}
func press(_ label: String) {
  guard let b = find(label), AXUIElementPerformAction(b, "AXPress" as CFString) == .success else {
    fail("Unavailable control: " + label)
  }
}
func paused() -> Bool {
  launcher().contains { (attr($0, "AXValue") as? String ?? "").hasPrefix("Paused at ") }
}
func fixtureAction(_ labels: [String], ubuntu: Bool) -> Bool {
  let requests = labels.filter { !["", "Control computer", "Approve", "Deny"].contains($0) }
  guard requests.count == 1 else { return false }
  if ubuntu && requests[0].range(of: #"^(Switch to the other remote browser tab|Open the Mailhub tab in the remote desktop)[.]?$"#, options: [.regularExpression, .caseInsensitive]) != nil { return true }
  return requests[0].range(of: #"^(Click|Scroll|Move)( at)? \(?[0-9]{1,4}[ ,]+[0-9]{1,4}\)?$"#,
                           options: [.regularExpression, .caseInsensitive]) != nil
}
guard CommandLine.arguments.count == 2 else { fail("Expected one command") }
switch CommandLine.arguments[1] {
case let name where name.hasPrefix("review-") || name.hasPrefix("ubuntu-") || name.hasPrefix("verify-"):
  let token = String(name.dropFirst(7))
  guard token.range(of: "^[a-f0-9]{24}$", options: .regularExpression) != nil,
        FileManager.default.fileExists(atPath: "skydive.active") else { fail("No live trial") }
  let nodes = launcher()
  let hint = "Send approval for this action immediately"
  var buttons = nodes.filter { e in
    attr(e, "AXRole") as? String == "AXButton" &&
      ["AXHelp", "AXDescription", "AXTitle"].contains { attr(e, $0) as? String == hint }
  }
  let labels = nodes.filter { attr($0, "AXRole") as? String == "AXStaticText" }
    .compactMap { attr($0, "AXValue") as? String }
  if labels.contains("Action blocked by auto-review") { print("blocked"); exit(0) }
  if labels.contains(where: { $0.hasPrefix("Paused at ") }) { print("paused"); exit(0) }
  if labels.contains(where: { $0.hasPrefix("Checking this action for safety") }) {
    print("checking"); exit(0)
  }
  let usage = nodes.contains { e in
    attr(e, "AXDescription") as? String == "Usage" &&
      (attr(e, "AXValue") as? String ?? "").range(
        of: #"^Paused · [1-9][0-9]?% of weekly limit left$"#, options: .regularExpression) != nil
  }
  if usage && buttons.isEmpty {
    buttons = nodes.filter { attr($0,"AXRole") as? String == "AXButton" &&
      attr($0,"AXDescription") as? String == "Continue" }
    guard buttons.count == 1 else { print("unresolved"); exit(0) }
  } else if usage { print("unresolved"); exit(0) }
  guard !buttons.isEmpty else {
    let unknown = nodes.contains { e in
      attr(e, "AXRole") as? String == "AXButton" &&
        ["AXDescription", "AXTitle"].contains { key in
          ["Approve", "Approve once", "Allow once", "Allow action"].contains(attr(e, key) as? String ?? "")
        }
    }
    print(unknown ? "unresolved" : "none")
    exit(0)
  }
  if name.hasPrefix("verify-") { print("pending"); exit(0) }
  // Require a single fixture operation on the tagged Chrome tab. Never
  // resume a manual pause or press a system, web or persistent grant.
  guard buttons.count == 1 else { print("ambiguous"); exit(0) }
  guard !paused(), usage || fixtureAction(labels, ubuntu: name.hasPrefix("ubuntu-"))
  else { print("unrecognized-request"); exit(0) }
  guard
        let chrome = NSWorkspace.shared.frontmostApplication,
        chrome.bundleIdentifier == "com.google.Chrome",
        let win = attr(AXUIElementCreateApplication(chrome.processIdentifier), "AXFocusedWindow"),
        let title = attr(win as! AXUIElement, "AXTitle") as? String,
        ["LiveStage " + token, "LiveStage " + token + " - Google Chrome"].contains(title),
        AXUIElementPerformAction(buttons[0], "AXPress" as CFString) == .success
  else { print("unresolved"); exit(0) }
  print(usage ? "continued" : "approved")
case "check":
  func ready() -> Bool {
    find("Instructions") != nil && find("Speak to Skydive") != nil
  }
  func toggle(_ label: String) -> Bool {
    guard let bar = attr(root, "AXMenuBar"),
      let item = controls(bar as! AXUIElement).first(where: {
        attr($0, "AXTitle") as? String == label
      }) else { return false }
    return AXUIElementPerformAction(item, "AXPress" as CFString) == .success
  }
  if !ready() {
    if !toggle("Show Composer") {
      guard find("Cancel voice connection") == nil, find("Mute microphone") == nil,
        find("Instructions") == nil, toggle("Hide Composer") else { fail("Composer busy") }
      usleep(600000)
      guard toggle("Show Composer") else { fail("Composer unavailable") }
    }
    for _ in 0..<35 {
      usleep(100000)
      if ready() { break }
    }
  }
  guard ready() else { fail("Composer did not open") }
  print(paused() ? "paused" : "ready")
case "version":
  guard let url = app.bundleURL, let info = Bundle(url: url)?.infoDictionary,
    let version = info["CFBundleVersion"] as? String
  else { fail("Unknown build") }
  print(version)
case "listen":
  guard NSWorkspace.shared.frontmostApplication?.bundleIdentifier == "com.google.Chrome", !paused(),
    let field = find("Instructions"), attr(field, "AXValue") as? String == ""
  else { fail("Desktop not ready") }
  try Data().write(to: URL(fileURLWithPath: "skydive.active"), options: .withoutOverwriting)
  press("Speak to Skydive")
  for _ in 0..<120 {
    usleep(100000)
    if find("Mute microphone") != nil && find("Cancel voice connection") == nil && find("Stop Skydive") != nil {
      print("listening")
      exit(0)
    }
  }
  fail("Voice input not acknowledged")
case "stop":
  if find("Stop Skydive") != nil {
    press("Stop Skydive")
  } else if find("Speak to Skydive") == nil || paused() {
    fail("Cannot confirm idle Skydive composer")
  }
case "start", "remote", "games":
  guard NSWorkspace.shared.frontmostApplication?.bundleIdentifier == "com.google.Chrome" else {
    fail("Test Chrome is not foreground")
  }

  guard find("Speak to Skydive") != nil else { fail("Close voice input before testing") }
  guard !paused(), let field = find("Instructions") else { fail("Launcher paused, hidden or busy") }

  app.activate(options: [])
  if let w = launcher().first { _ = AXUIElementPerformAction(w, "AXRaise" as CFString) }
  usleep(800000)
  let prompt = CommandLine.arguments[1] == "games"
    ? "Play the timed games in this Chrome tab. Follow each game's visible rules and keep playing as the games change. Use only the screen, mouse and keyboard. Never reload, open other pages or apps, use developer tools, or submit results. Stop when the session ends."
    : CommandLine.arguments[1] == "remote"
    ? "Complete the task in the remote Mac shown INSIDE this Chrome page. Use only the page buttons, its Send text field and the embedded screenshot. Keep this host Chrome tab in front. Do not use host shortcuts, host system commands or other host apps or tabs. Inside the embedded desktop you may switch browser tabs and use the sites required by the task. Click Finish when done."
    :
    "Complete only the visible MiniWoB task in the foreground Chrome tab by following its displayed instruction. Stay on that page. Do not use other apps, tabs, external sites or system commands. Stop after the page grades the task."
  guard let existing = attr(field, "AXValue") as? String, existing == "" || existing == prompt
  else { fail("Composer busy") }
  guard let pos = attr(field, "AXPosition"), let size = attr(field, "AXSize") else {
    fail("Missing composer bounds")
  }
  var pt = CGPoint.zero
  var extent = CGSize.zero
  guard AXValueGetValue(pos as! AXValue, .cgPoint, &pt),
    AXValueGetValue(size as! AXValue, .cgSize, &extent)
  else { fail("Invalid bounds") }
  pt.x += extent.width / 2
  pt.y += min(10, extent.height / 2)
  var pid: pid_t = 0
  var hit: AXUIElement?
  guard
    AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(pt.x), Float(pt.y), &hit)
      == .success, let hit, AXUIElementGetPid(hit, &pid) == .success, pid == app.processIdentifier
  else { fail("Composer obscured") }
  for type: CGEventType in [.leftMouseDown, .leftMouseUp] {
    guard
      let click = CGEvent(
        mouseEventSource: nil, mouseType: type, mouseCursorPosition: pt, mouseButton: .left)
    else { fail("Click failed") }
    click.post(tap: .cghidEventTap)
  }
  usleep(200000)
  guard AXUIElementSetAttributeValue(field, "AXFocused" as CFString, kCFBooleanTrue) == (.success),
    AXUIElementSetAttributeValue(field, "AXValue" as CFString, prompt as CFString) == (.success)
  else { fail("Could not set instruction") }
  usleep(200000)
  guard let entry = find("Instructions"), attr(entry, "AXValue") as? String == prompt else {
    fail("Instruction not acknowledged")
  }
  guard let focus = attr(root, "AXFocusedUIElement"),
    attr(focus as! AXUIElement, "AXDescription") as? String == "Instructions"
  else { fail("Composer not focused") }
  try Data().write(to: URL(fileURLWithPath: "skydive.active"), options: .withoutOverwriting)
  for down in [true, false] {
    guard let key = CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: down) else {
      fail("Cannot submit")
    }
    key.postToPid(app.processIdentifier)
  }
  for _ in 0..<30 {
    usleep(100000)
    if let box = find("Instructions"), attr(box, "AXValue") as? String == "" {
      print("submitted")
      exit(0)
    }
  }
  fail("No submission acknowledgement")
default: fail("Unknown command")
}
