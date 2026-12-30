import type { AvatarMood } from './AvatarStage'
export type RobotMood = AvatarMood | 'typing' | 'sleep'
type Paint = [
  fill: string | CanvasGradient | null,
  stroke?: string,
  width?: number,
]
// Shared 600-unit artwork. Desktop atlas frames are sampled from this renderer.
export function paintRobot(
  g: CanvasRenderingContext2D,
  mood: RobotMood,
  t: number,
  x: number,
  y: number,
  waveAge: number,
  ambient = true,
) {
  const c = g.canvas
  function grad(
    a: number,
    b: number,
    d: number,
    e: number,
    ...colors: string[]
  ) {
    let r = g.createLinearGradient(a, b, d, e)
    colors.forEach((s, i) => r.addColorStop(i / (colors.length - 1), s))
    return r
  }
  function paint(...[f, s, w = 1]: Paint) {
    if (f) {
      g.fillStyle = f
      g.fill()
    }
    if (s) {
      g.lineWidth = w
      g.strokeStyle = s
      g.stroke()
    }
  }
  function oval(a: number, b: number, w: number, h: number, ...args: Paint) {
    g.beginPath()
    g.ellipse(a, b, w, h, 0, 0, 7)
    paint(...args)
  }
  function box(
    a: number,
    b: number,
    w: number,
    h: number,
    r: number,
    ...args: Paint
  ) {
    g.beginPath()
    g.roundRect(a, b, w, h, r)
    paint(...args)
  }
  function path(p: string, ...[f, s, w = 1]: Paint) {
    let r = new Path2D(p)
    if (f) {
      g.fillStyle = f
      g.fill(r)
    }
    if (s) {
      g.strokeStyle = s
      g.lineWidth = w
      g.stroke(r)
    }
  }
  function glow(color: string, n: number) {
    g.shadowColor = color
    g.shadowBlur = (n * c.width) / 600
  }

  let [white, light, mid, dark, led, ink] = [
      '#ffffff',
      '#dce3ec',
      '#909aaa',
      '#333f50',
      '#88eaff',
      '#13243a',
    ],
    clock = waveAge,
    hi = clock < 2 ? Math.min(1, clock * 6, (2 - clock) * 5) : 0
  const happy = hi > 0.4 || mood === 'done'
  if (mood === 'approval') led = '#ffbb46'
  if (mood === 'error') led = '#ff707c'
  if (mood === 'tool') led = '#bb94ff'
  if (mood === 'done') led = '#67ffb8'
  if (mood === 'typing') y = 0.92
  if (mood === 'tool') x = Math.sin(t * 3) * 0.65
  if (mood === 'approval') x = 0.45
  if (mood === 'sleep') y = 1
  const bounce = 10 * Math.sin(t * 1.95) - hi * 8,
    turn = x * 0.88 + 0.12 * Math.sin(t),
    nod = y * 0.82 + 0.1 * Math.cos(t * 1.3)
  const shell = (a: number, b: number, d: number, e: number) =>
    grad(a, b, d, e, white, light, mid, dark, light)
  g.setTransform(c.width / 600, 0, 0, c.width / 600, c.width / 2, c.width / 2)
  g.clearRect(-300, -300, 600, 600)
  g.lineCap = 'round'
  g.lineJoin = 'round'
  if (ambient) {
    let haze = g.createRadialGradient(0, 0, 30, 0, 0, 276)
    haze.addColorStop(0, led + '30')
    haze.addColorStop(1, led + '00')
    oval(0, 0, 280, 280, haze)
    g.save()
    g.translate(0, 235)
    g.scale(1, 0.08)
    glow(led, 10)
    oval(0, 0, 69 + bounce, 61, led + '40')
    g.restore()
  }
  g.translate(0, bounce)
  g.save()
  g.rotate(0.045 * turn)
  for (let side of [-1, 1]) {
    g.save()
    g.scale(side, 1)
    g.translate(89 + (side === 1 ? hi * 13 : 0), 62)
    oval(0, 0, 23, 22, ink, mid, 3)
    g.rotate(
      -0.43 -
        0.12 * Math.sin(t * 1.95) +
        (side === 1 ? hi * (-1.61 + 0.25 * Math.sin(clock * 14)) : 0),
    )
    g.scale(1, side === 1 ? 1 + 0.19 * hi : 1)
    oval(0, 51, 24, 55, shell(-21, 28, 27, 48), white, 1.3)
    oval(0, 90, 10, 5, dark)
    oval(0, 90, 7, 2, led)
    g.restore()
  }
  box(-42, 10, 84, 65, 16, ink)
  path(
    'M-84 58 Q-79 27 0 30 Q79 27 84 58 C91 101 59 180 0 182 C-59 180 -91 101 -84 58Z',
    grad(-60, 49, 21, 197, dark, mid, light, white, light, mid, dark),
    light,
    2,
  )
  path('M-68 130 Q0 169 68 130', null, dark + '90', 2)
  g.save()
  g.translate(10 * turn, 101)
  box(-29, -23, 58, 46, 19, ink, mid, 2)
  glow(led, 7)
  path(
    'M-15 -10v10a10 10 0 0 0 20 0v-10M-5 -10v10a10 10 0 0 0 20 0v-10',
    null,
    led,
    3.4,
  )
  g.restore()
  g.restore()
  g.translate(turn * 9, -57 + nod * 5)
  g.rotate(0.08 * turn + 0.035 * Math.sin(t * 1.25) - hi * 0.11)
  g.save()
  g.translate(-16 * turn, -93)
  g.rotate(0.13 * Math.sin(t * 2) + turn * 0.2)
  box(-5, -43, 10, 47, 4, shell(-5, 0, 6, 0))
  oval(0, -43, 14, 14, dark, light, 2)
  glow(led, 15)
  oval(0, -43, 9, 9, led)
  oval(-3, -46, 3, 3, white)
  g.restore()
  for (let side of [-1, 1]) {
    g.save()
    g.scale(side, 1)
    g.translate(150 - 11 * side * turn, 3)
    box(-8, -48, 32, 96, 14, ink, mid, 3)
    box(11, -37, 20, 74, 10, shell(12, -31, 32, 34))
    glow(led, 9)
    box(17, -20, 5, 40, 3, led)
    g.restore()
  }
  box(
    -158,
    -107,
    316,
    214,
    91,
    grad(-12, -107, 11, 108, white, light, mid, dark, mid, light),
    white,
    2,
  )
  g.save()
  g.clip()
  let sideLight = grad(
    -158,
    0,
    158,
    0,
    dark + 'bb',
    white + '30',
    white + '00',
    white + '00',
    white + '40',
    dark + 'ad',
  )
  g.fillStyle = sideLight
  g.fillRect(-160, -110, 320, 220)
  path('M-133 -69 Q-96 -110 32 -96', null, '#ffffff88', 4)
  g.translate(turn * 24, nod * 16 + 4)
  g.scale(1 - 0.055 * Math.abs(turn), 1 - 0.04 * Math.abs(nod))
  box(-137, -82, 274, 164, 72, grad(0, -82, 0, 82, dark, mid, white))
  box(
    -132,
    -77,
    264,
    154,
    67,
    grad(0, -77, 0, 77, '#01040b', ink, '#040813', '#02050a', ink),
    dark,
    2,
  )
  g.save()
  g.clip()
  path(
    'M-135 8 Q-62 -65 140 -33 L139 -83 H-135Z',
    grad(0, -80, 0, 0, '#ffffff45', '#ffffff00'),
  )
  path('M-119 -27 Q-104 -64 -63 -65', null, '#ffffff55', 3)
  path('M55 69 Q107 70 121 28', null, led + '55', 2)
  g.translate(turn * 16, nod * 9)
  const blink =
    mood === 'sleep' ? 0 : 1 - Math.exp(-Math.pow(((t % 4.1) - 3.6) * 17, 2))
  for (let s of [-1, 1]) {
    g.save()
    g.translate(54 * s, -4)
    glow(led, 22)
    if (mood === 'error') path('M-12 -12L12 12M12 -12L-12 12', null, led, 7)
    else if (happy) path('M-16 3 Q0 -24 16 3', null, led, 10)
    else {
      let h = 3 + blink * 44
      box(-11, -h / 2, 22, h, 11, grad(0, -24, 0, 25, white, led, led))
      glow(led, 6)
      box(-7, -h * 0.39, 14, h * 0.78, 8, led)
    }
    g.restore()
  }
  glow(led, 8)
  if (mood === 'streaming') {
    for (let i = -2; i <= 2; i++) {
      let h = 5 + 14 * Math.abs(Math.sin(i * 0.8 + t * 9))
      box(i * 10 - 3, 26 - h / 2, 6, h, 3, led)
    }
  } else if (mood === 'approval') path('M-13 27 H13', null, led, 5)
  else
    path(
      mood === 'error' ? 'M-13 32 Q0 19 13 32' : 'M-13 25 Q0 38 13 25',
      null,
      led,
      4,
    )
  g.restore()
  g.restore()
}
