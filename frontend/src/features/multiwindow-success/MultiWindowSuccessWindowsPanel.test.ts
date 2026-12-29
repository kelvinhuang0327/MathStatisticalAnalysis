// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import multiwindowSuccessWindows from '../../api/__fixtures__/multiwindow-success-windows.json'
import MultiWindowSuccessWindowsPanel from './MultiWindowSuccessWindowsPanel.vue'

describe('MultiWindowSuccessWindowsPanel', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('requests exact fractions and exposes a tiny adjusted p-value magnitude without changing its text', async () => {
    const response = structuredClone(multiwindowSuccessWindows)
    response.rows[0]!.by_adjusted_p_value = {
      numerator: '1',
      denominator: `1${'0'.repeat(30)}`,
      decimal_18: '0.000000000000000000',
    }
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(response), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const wrapper = mount(MultiWindowSuccessWindowsPanel, {
      props: { lottery: 'T539', runId: 'SYNTHETIC_T539_RUN' },
    })
    await flushPromises()

    const adjustedPValue = wrapper.find('tbody tr:first-child td:nth-child(6)')
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/t539-historical/runs/SYNTHETIC_T539_RUN/success-windows?exact=true',
      expect.objectContaining({ method: 'GET' }),
    )
    expect(adjustedPValue.text()).toBe(`0.000000000000000000 (1/${`1${'0'.repeat(30)}`})`)
    expect(adjustedPValue.attributes('title')).toBe('Approximate order of magnitude: 10^-30')
  })
})
