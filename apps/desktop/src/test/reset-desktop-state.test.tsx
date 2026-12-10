import { describe, expect, it } from 'vitest'

import { resetDesktopTestState } from './reset-desktop-state'

// jsdom keeps the sheet of a <style> nested inside a removed subtree (xterm's renderer nests
// three per Terminal). The per-test reset must drop those sheets, or every later
// getComputedStyle / *ByRole query in the same isolate:false worker has to scan them.
function mountNestedStyle(): { host: HTMLDivElement; style: HTMLStyleElement } {
  const host = document.createElement('div')
  const screen = document.createElement('div')
  const style = document.createElement('style')

  style.textContent = '.reset-probe { color: red; }'
  screen.append(style)
  host.append(screen)
  document.body.append(host)

  return { host, style }
}

describe('resetDesktopTestState', () => {
  it('drops the sheet of a nested <style> whose subtree the test removed', () => {
    const before = document.styleSheets.length
    const { host, style } = mountNestedStyle()

    expect(document.styleSheets.length).toBe(before + 1)

    host.remove()
    resetDesktopTestState()

    expect(style.isConnected).toBe(false)
    expect(document.styleSheets.length).toBe(before)
    expect(style.textContent).toBe('.reset-probe { color: red; }')
  })

  it('drops the sheet of a nested <style> that clearing the body removes', () => {
    const before = document.styleSheets.length

    mountNestedStyle()
    resetDesktopTestState()

    expect(document.styleSheets.length).toBe(before)
  })

  it('keeps the sheet of a <style> that is still in the document', () => {
    const live = document.createElement('style')

    live.textContent = '.reset-live { color: blue; }'
    document.head.append(live)

    try {
      resetDesktopTestState()

      expect([...document.styleSheets]).toContain(live.sheet)
    } finally {
      live.remove()
    }
  })
})
