// Coloured popup, top right, run by notify.py:
//   osascript -l JavaScript alert.js <title> <text> <rrggbb> <slot> <seconds>
// macOS draws its own notifications and gives no control over their colour.
// It never takes keyboard focus. The ✕ closes it, and so does a swipe to the
// right: two fingers on the trackpad, or a drag with the mouse.
ObjC.import("AppKit");

function label(text, size, bold, rect) {
  const l = $.NSTextField.labelWithString($(text));
  l.frame = rect;
  l.font = bold ? $.NSFont.boldSystemFontOfSize(size) : $.NSFont.systemFontOfSize(size);
  l.textColor = $.NSColor.whiteColor;
  l.lineBreakMode = 4;                                  // cut the tail with "…"
  return l;
}

function run(argv) {
  const [title, text, hex, slot, seconds] = argv;
  const W = 400, H = 92, GAP = 12;
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy(1);                           // accessory: no Dock icon
  const v = $.NSScreen.mainScreen.visibleFrame;
  const rect = $.NSMakeRect(v.origin.x + v.size.width - W - GAP,
    v.origin.y + v.size.height - (H + GAP) * (Number(slot) + 1), W, H);
  const win = $.NSPanel.alloc.initWithContentRectStyleMaskBackingDefer(rect, 128, 2, false);
  win.level = 25;                                       // above normal windows
  win.collectionBehavior = 1 | 16 | 256;                // every Space, full screen too
  win.hidesOnDeactivate = false;
  win.opaque = false;
  win.backgroundColor = $.NSColor.clearColor;
  win.hasShadow = true;

  const c = [0, 2, 4].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const box = $.NSBox.alloc.initWithFrame($.NSMakeRect(0, 0, W, H));
  box.boxType = 4;                                      // custom: plain filled box
  box.titlePosition = 0;
  box.borderWidth = 0;
  box.cornerRadius = 14;
  box.contentViewMargins = $.NSMakeSize(0, 0);
  box.fillColor = $.NSColor.colorWithSRGBRedGreenBlueAlpha(c[0], c[1], c[2], 1);
  box.contentView.addSubview(label("Agent OS", 11, false, $.NSMakeRect(18, 66, W - 80, 16)));
  box.contentView.addSubview(label("✕", 17, true, $.NSMakeRect(W - 34, H - 34, 24, 24)));
  box.contentView.addSubview(label(text, 17, true, $.NSMakeRect(18, 38, W - 36, 24)));
  box.contentView.addSubview(label(title, 13, false, $.NSMakeRect(18, 14, W - 36, 18)));
  win.contentView = box;
  win.orderFrontRegardless;
  const sound = $.NSSound.soundNamed("Glass");
  if (!sound.isNil()) sound.play;

  const x0 = rect.origin.x, y0 = rect.origin.y;
  const SWIPE = 80;                                     // points to the right that close it
  let moved = 0, grab = null;
  const place = (dx) => {
    moved = Math.max(0, dx);
    win.setFrameOrigin($.NSMakePoint(x0 + moved, y0));
    win.alphaValue = Math.max(0.3, 1 - moved / W);
  };
  // true = far enough, close; otherwise it goes back to its place
  const release = () => { if (moved >= SWIPE) return true; place(0); return false; };

  const end = $.NSDate.dateWithTimeIntervalSinceNow(Number(seconds));
  // 0x7fffffff: every mouse, key and scroll event ($.NSUIntegerMax is undefined here)
  while (end.timeIntervalSinceNow > 0) {
    const e = app.nextEventMatchingMaskUntilDateInModeDequeue(
      0x7fffffff, end, $.NSDefaultRunLoopMode, true);
    if (e.isNil()) break;
    const type = Number(e.type);
    if (type === 1) {                                   // mouse down
      const at = e.locationInWindow;
      if (at.x >= W - 44 && at.y >= H - 44) break;      // on the ✕
      grab = at.x + win.frame.origin.x;
    } else if (type === 6 && grab !== null) {           // dragged
      place(e.locationInWindow.x + win.frame.origin.x - grab);
    } else if (type === 2 && grab !== null) {           // mouse up
      grab = null;
      if (release()) break;
    } else if (type === 22) {                           // two-finger scroll
      const phase = Number(e.phase);                    // 0: wheel mouse or after-glide
      const dx = Number(e.scrollingDeltaX);
      if (phase === 1 || phase === 4) place(moved + (e.isDirectionInvertedFromDevice ? dx : -dx));
      if ((phase === 8 || phase === 16) && release()) break;
    } else {
      app.sendEvent(e);
    }
  }
}
