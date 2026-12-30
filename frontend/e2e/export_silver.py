"""Regenerate the web thumbnail and desktop atlas from paintRobot.ts (Edge + Playwright)."""

import base64
import subprocess
from pathlib import Path

from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1]
ASSETS = FRONTEND.parent / "src/universal_agent/interfaces/desktop/assets"


def export() -> None:
    script = subprocess.check_output(
        [
            "node",
            "-e",
            """
            const source = require('fs').readFileSync('src/avatar/paintRobot.ts','utf8')
            import('vite').then(async v => {
              const result = await v.transformWithOxc(source, 'paintRobot.ts', {lang:'ts'})
              process.stdout.write(result.code.replace('export function', 'function'))
            })
            """,
        ],
        cwd=FRONTEND,
        text=True,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge")
        page = browser.new_page()
        page.add_script_tag(content=script)
        images = page.evaluate("""() => {
          const frame = document.createElement('canvas')
          const atlas = document.createElement('canvas')
          const icon = document.createElement('canvas')
          frame.width = frame.height = 480
          icon.width = icon.height = 160
          const moods = ['idle','streaming','tool','approval','error','done']
          atlas.width = 320 * 8
          atlas.height = 320 * moods.length
          moods.forEach((mood,row) => {
            for (let i=0; i<8; i++) {
              const time = row === 0 && i === 7 ? 3.6 : i * Math.PI / 12
              paintRobot(frame.getContext('2d'),mood,time,-.23,0,row===5 ? i/5 : 10,false)
              atlas.getContext('2d').drawImage(frame,40,28,400,400,i*320,row*320,320,320)
              if (!row && !i) icon.getContext('2d').drawImage(frame,83,44,306,306,0,0,160,160)
            }
          })
          return [icon,atlas].map(c=>c.toDataURL().split(',')[1])
        }""")
        browser.close()
    (FRONTEND / "public/silver.png").write_bytes(base64.b64decode(images[0]))
    (ASSETS / "silver-atlas.png").write_bytes(base64.b64decode(images[1]))


if __name__ == "__main__":
    export()
