// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import ReplayPairComparison from '../src/features/replay-history/ReplayPairComparison.vue'
import { compareReplayRuns } from '../src/features/replay-history/replayPairComparison'

vi.mock('../src/features/replay-history/replayPairComparison', () => ({
  compareReplayRuns: vi.fn(async () => ({
    firstDate: '2026-06-01', lastDate: '2026-11-17', sharedTargets: 50,
    evaluated: 49, excluded: 1, leftOnlyTargets: 1, rightOnlyTargets: 1,
    reasons: { '執行未完成': 1 }, differencePercentagePoints: 100 / 49,
    rows: [
      { strategyId: 'candidate', strategyVersion: 'v1', successes: 8, evaluated: 49, rate: 8 / 49, rank: 1 },
      { strategyId: 'baseline', strategyVersion: 'v1', successes: 7, evaluated: 49, rate: 7 / 49, rank: 2 },
    ],
  })),
}))

afterEach(() => vi.clearAllMocks())

it('shows the compared denominator, failure, ranks and a stable baseline difference', async () => {
  const wrapper = mount(ReplayPairComparison)
  const inputs = wrapper.findAll('input')
  await inputs[2]!.setValue('candidate-run')
  await inputs[5]!.setValue('baseline-run')
  await wrapper.get('select').setValue('50')
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.find('[data-testid="replay-pair-results"]').exists()).toBe(true))
  expect(wrapper.text()).toContain('可評估 49 期')
  expect(wrapper.text()).toContain('執行未完成 1 期')
  expect(wrapper.text()).toContain('8 / 49')
  expect(wrapper.text()).toContain('7 / 49')
  expect(wrapper.text()).toContain('2.041 個百分點')
  expect(wrapper.text()).toContain('最近 50 個共同期別')
  expect(wrapper.text()).toContain('candidate-run')
  expect(wrapper.text()).toContain('baseline-run')
  await inputs[2]!.setValue('edited-after-comparison')
  await wrapper.get('select').setValue('300')
  expect(wrapper.text()).toContain('2.041 個百分點')
  const results = wrapper.get('[data-testid="replay-pair-results"]')
  expect(results.text()).toContain('candidate-run')
  expect(results.text()).not.toContain('edited-after-comparison')
  expect(results.text()).toContain('最近 50 個共同期別')
  expect(results.text()).toContain('輸入條件已變更')
  await inputs[2]!.setValue('candidate-run')
  await wrapper.get('select').setValue('50')
  expect(results.text()).not.toContain('輸入條件已變更')
  await inputs[2]!.setValue('second-run')
  await wrapper.get('select').setValue('ALL')
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.get('[data-testid="replay-pair-results"]').text()).toContain('second-run'))
  expect(wrapper.get('[data-testid="replay-pair-results"]').text()).toContain('全部共同期別')
  expect(wrapper.get('[data-testid="replay-pair-results"]').text()).not.toContain('輸入條件已變更')
})

it('does not display an earlier result when a new comparison fails', async () => {
  const wrapper = mount(ReplayPairComparison)
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.find('[data-testid="replay-pair-results"]').exists()).toBe(true))
  vi.mocked(compareReplayRuns).mockRejectedValueOnce(new Error('讀取失敗'))
  await wrapper.get('form').trigger('submit')
  await vi.waitFor(() => expect(wrapper.get('[role="alert"]').text()).toContain('讀取失敗'))
  expect(wrapper.find('[data-testid="replay-pair-results"]').exists()).toBe(false)
})

it('keeps the submitted conditions when inputs change before the response arrives', async () => {
  let complete!: (value: Awaited<ReturnType<typeof compareReplayRuns>>) => void
  const pending = new Promise<Awaited<ReturnType<typeof compareReplayRuns>>>((resolve) => { complete = resolve })
  vi.mocked(compareReplayRuns).mockReturnValueOnce(pending)
  const wrapper = mount(ReplayPairComparison)
  const inputs = wrapper.findAll('input')
  await inputs[2]!.setValue('initial-run')
  await inputs[5]!.setValue('other-run')
  await wrapper.get('form').trigger('submit')
  await inputs[2]!.setValue('new-run')
  complete({
    firstDate: '2026-01-01', lastDate: '2026-01-01', sharedTargets: 1,
    evaluated: 1, excluded: 0, leftOnlyTargets: 0, rightOnlyTargets: 0,
    reasons: {}, differencePercentagePoints: 0,
    rows: [{ strategyId: 'candidate', strategyVersion: 'v1', successes: 0, evaluated: 1, rate: 0, rank: 1 }],
  })
  await vi.waitFor(() => expect(wrapper.find('[data-testid="replay-pair-results"]').exists()).toBe(true))
  const results = wrapper.get('[data-testid="replay-pair-results"]')
  expect(results.text()).toContain('initial-run')
  expect(results.text()).not.toContain('new-run')
  expect(results.text()).toContain('輸入條件已變更')
})
