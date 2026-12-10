// Diagnostic only (scratch branch, never merged): print the shared jsdom worker state a previous
// file left behind, and how long a computed-style read and a role query take on it.
import { render, screen } from '@testing-library/react'
import { it } from 'vitest'

it('prints the worker state left by earlier files', () => {
  let rules = 0

  for (const sheet of Array.from(document.styleSheets)) {
    try {
      rules += sheet.cssRules.length
    } catch {
      rules += 0
    }
  }

  const button = document.createElement('button')
  document.body.append(button)
  const t0 = performance.now()

  for (let i = 0; i < 200; i += 1) {
    void getComputedStyle(button).display
  }

  const t1 = performance.now()
  render(
    <div>
      {Array.from({ length: 60 }, (_, i) => (
        <button key={i} type="button">
          b{i}
        </button>
      ))}
    </div>
  )
  const t2 = performance.now()

  for (let i = 0; i < 20; i += 1) {
    screen.queryAllByRole('button')
  }

  const t3 = performance.now()
  console.log(
    'WORKER-STATE ' +
      JSON.stringify({
        sheets: document.styleSheets.length,
        rules,
        headChildren: document.head.children.length,
        head: document.head.innerHTML.slice(0, 400),
        htmlChildren: document.documentElement.children.length,
        elements: document.getElementsByTagName('*').length,
        windowKeys: Object.keys(window).length,
        matchMedia: typeof window.matchMedia,
        computedStyle200ms: Math.round(t1 - t0),
        roleQuery20ms: Math.round(t3 - t2)
      })
  )
})
