# Savvy overlay

`shell/overlay.html` is a single self-contained cue layer for Savvy's guide mode.
It draws a pulsing cursor marker and annotation shapes on a fully transparent,
click-through canvas. It is render-only: no screen capture, no input handling,
no network requests, no external assets.

Open it directly in a browser to try it, or embed it as described below.

## Embedding

### iframe

The iframe element itself must be transparent and click-through, otherwise it
swallows clicks even though the canvas inside does not:

```html
<iframe
  src="overlay.html"
  aria-hidden="true"
  tabindex="-1"
  style="position:fixed; inset:0; width:100%; height:100%; border:0;
         background:transparent; pointer-events:none; z-index:2147483647">
</iframe>
```

### Electron / WebView2 (desktop shell)

- Electron: create the window with `transparent: true`, `frame: false`,
  `alwaysOnTop: true`, then call
  `win.setIgnoreMouseEvents(true, { forward: true })` and load `overlay.html`.
- WebView2: set `DefaultBackgroundColor = Color.Transparent` and make the host
  control click-through (`WS_EX_TRANSPARENT | WS_EX_LAYERED`, or
  `IsHitTestVisible = false` on XAML). Window-level transparency is the host's
  job; the page itself has a transparent background.

## JavaScript API

`window.SavvyOverlay` is available once the page loads. All coordinates are CSS
pixels in the overlay viewport (origin top-left), independent of
`devicePixelRatio`.

| Call | Effect |
| --- | --- |
| `point(x, y, label, screen)` | Pulsing cursor marker with a label pill. Persists until `clear()`, or until another point on the same `screen` replaces it. `screen` defaults to `1`. |
| `circle(x, y, r, color)` | Stroked circle. `color` optional. |
| `arrow(x1, y1, x2, y2)` | Line with an arrowhead. |
| `highlight(x, y, w, h)` | Translucent filled rectangle. |
| `box(x, y, w, h)` | Stroked rounded rectangle. |
| `label(x, y, text)` | Small pill containing `text`, top-left anchored at `x, y`. |
| `clear()` | Remove every cue. |
| `parseTags(text)` | Extract point tags from a model reply. Returns `[{ x, y, label, screen }]`. |
| `demo()` | Replay a scripted scene for screenshots. |

Example:

```js
SavvyOverlay.point(320, 480, 'Search', 1);
SavvyOverlay.circle(320, 480, 60);
SavvyOverlay.arrow(700, 640, 380, 520);
SavvyOverlay.label(700, 650, 'Type in the search bar');
```

Annotation shapes (`circle`, `arrow`, `highlight`, `box`, `label`) fade out 6 s
after creation. Set `window.SAVVY_FADE_MS` before drawing to change that
(for example `window.SAVVY_FADE_MS = 3000`). Point markers do not expire.

## Tag grammar

The model embeds point tags in its reply text:

```
[POINT:x,y:label:screenN]
```

- `x`, `y` - numbers (decimals and negatives allowed)
- `label` - pill text; must not contain `:` or `]`
- `screenN` - display index; `screen` prefix and the whole field are optional
  and default to `1`

Parsing is case-insensitive and tolerates whitespace:

```
[POINT:320,480:Search:1]
[point: 12, 34 : Save : 2]
[POINT:40,80:Next:screen2]
```

`parseTags` returns one object per valid tag and silently drops malformed ones:

```js
SavvyOverlay.parseTags('Click here [POINT:320,480:Search:1] then save [point: 12, 34 : Save : 2]');
// [ { x: 320, y: 480, label: 'Search', screen: 1 },
//   { x: 12,  y: 34,  label: 'Save',   screen: 2 } ]

SavvyOverlay.parseTags('[POINT:a,b:x:1]'); // []
```

## Click-through guarantee

- The canvas is `position:fixed`, `pointer-events:none`, `z-index:2147483647`,
  `aria-hidden="true"`, and has no focusable elements.
- The page registers no pointer, keyboard or wheel listeners. It cannot
  receive or consume input.
- When embedded, the host element (iframe, window, WebView2 control) must also
  be configured to ignore mouse events, as shown above. That is the only part
  the page cannot enforce itself.

## Rendering behaviour

- High-DPI aware: the backing store is scaled by `devicePixelRatio` while the
  API keeps CSS-pixel coordinates.
- Resize-safe: the canvas re-sizes and redraws on `resize`.
- Reduced motion: set `window.SAVVY_REDUCED_MOTION = true` (or the OS
  `prefers-reduced-motion` setting) and the marker stops pulsing.
- Transparent background, so only the cues are visible over whatever is
  beneath the overlay.
