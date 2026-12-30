import { test, expect } from '@playwright/test'
import { writeFile } from 'node:fs/promises'
import { execFileSync } from 'node:child_process'
import { join } from 'node:path'
import { yukiFixture, pairUI, currentConnection } from '../../fixtures/backend'
import { activeCharacterName } from '../../fixtures/active-character'

type Probe = { started: number; seen: Record<string, { id: string; at: number }> }
type DisplayWindow = Window & { probe: Probe }

test('First answer and complete delivery visible in the original conversation', async () => {
  test.setTimeout(120000)
  const rig = await yukiFixture()
  const app = await rig.launch('display')
  let success = false
  try {
    const p = await app.firstWindow()
    await pairUI(p, rig.base, await rig.code())
    const box = p.getByRole('textbox', {
      name: '和 ' + (await activeCharacterName(p)) + ' 說點什麼',
      exact: true,
    })
    const { characterId } = await currentConnection(p)
    const turns = []
    for (let i = 1; i <= 9; i++) {
      const mode = (i - 1) % 3
      const question = 'Report number ' + i
      const answer = ['Direct', 'Index', 'Figure'][mode] + ' ' + i
      const expected = [question, answer]
      if (mode) expected.push('Source https://example.org/report/' + i)
      await box.fill(question)
      await p.evaluate((expected) => {
        const probe: Probe = { started: 0, seen: {} }
        Object.assign(window, { probe })
        const button = document.querySelector('button[aria-label="送出"]')
        if (!button) throw Error('send button missing')
        button.addEventListener(
          'click',
          () => {
            probe.started = Date.now()
          },
          { capture: true, once: true },
        )
        function frame() {
          if (probe.started && !document.hidden) {
            for (const article of document.querySelectorAll<HTMLElement>(
              'article[data-event-id]',
            )) {
              const id = article.dataset.eventId!
              const rect = article.getBoundingClientRect()
              if (
                !rect.width ||
                !rect.height ||
                rect.top >= innerHeight ||
                rect.bottom <= 0 ||
                !article.checkVisibility({ opacityProperty: true, visibilityProperty: true })
              )
                continue
              for (const text of expected)
                if (!probe.seen[text] && article.innerText.includes(text))
                  probe.seen[text] = { id, at: Date.now() }
            }
          }
          if (expected.some((text) => !probe.seen[text])) requestAnimationFrame(frame)
        }
        requestAnimationFrame(frame)
      }, expected)
      await p.getByRole('button', { name: '送出', exact: true }).click()
      await expect(p.getByText(answer, { exact: true })).toBeVisible({ timeout: 9000 })
      await p.waitForFunction(
        (n) => Object.keys((window as DisplayWindow).probe.seen).length === n,
        expected.length,
        { timeout: 5000 },
      )
      const sample = await p.evaluate((e) => {
        const { started, seen } = (window as DisplayWindow).probe
        return { started, rows: e.map((t) => seen[t]) }
      }, expected)
      turns.push(sample)
      await expect
        .poll(
          () =>
            p.evaluate(
              async ({ characterId, eventId }) => {
                const r = await window.yuki.client.read(characterId, {
                  kind: 'event-request',
                  eventId,
                })
                if (!r.ok) throw Error(r.code)
                return r.value as { turn?: { state: string }; result_event_ids: number[] }
              },
              { characterId, eventId: Number(sample.rows[0].id) },
            ),
          { timeout: 5000 },
        )
        .toMatchObject({
          turn: { state: 'ended' },
          result_event_ids: sample.rows.slice(1).map((r: { id: string }) => Number(r.id)),
        })
    }
    await p.screenshot({ path: test.info().outputPath('visible.png') })
    await app.close()
    await rig.stop()
    const evidence = execFileSync(
      process.env.PYTHON!,
      [join(process.env.SCENARIO!, 'verify.py'), rig.root],
      { input: JSON.stringify(turns) },
    )
    await writeFile(test.info().outputPath('display.json'), evidence)
    success = true
  } finally {
    if (!success) await app.close().catch(() => {})
    await rig.close(success)
  }
})
