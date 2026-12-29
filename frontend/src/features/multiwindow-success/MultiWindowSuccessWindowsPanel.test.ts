// @vitest-environment jsdom

import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'

import multiwindowSuccessWindows from '../../api/__fixtures__/multiwindow-success-windows.json'
import MultiWindowSuccessWindowsPanel from './MultiWindowSuccessWindowsPanel.vue'

function encodeUnsignedInteger(value: bigint): string {
  const bytes: number[] = []
  for (let remaining = value; remaining > 0n; remaining >>= 8n) {
    bytes.unshift(Number(remaining & 0xffn))
  }
  return btoa(String.fromCharCode(...bytes))
}

describe('MultiWindowSuccessWindowsPanel', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('requests compact fractions and preserves a tiny adjusted p-value magnitude', async () => {
    const response = structuredClone(multiwindowSuccessWindows)
    const compactResponse = response as unknown as {
      displayed_exact_rational_binary: [string, string][]
      rows: {
        by_adjusted_p_value_exact_ref: number | null
        by_adjusted_p_value: {
          numerator: string | null
          denominator: string | null
          decimal_18: string
        }
      }[]
    }
    const adjustedPValueRow = compactResponse.rows[0]!
    adjustedPValueRow.by_adjusted_p_value_exact_ref = compactResponse.displayed_exact_rational_binary.length
    compactResponse.displayed_exact_rational_binary.push([
      encodeUnsignedInteger(1n),
      encodeUnsignedInteger(10n ** 30n),
    ])
    adjustedPValueRow.by_adjusted_p_value = {
      ...adjustedPValueRow.by_adjusted_p_value,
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
      '/api/v1/t539-historical/runs/SYNTHETIC_T539_RUN/success-windows',
      expect.objectContaining({ method: 'GET' }),
    )
    expect(adjustedPValue.text()).toBe(`0.000000000000000000 (1/${`1${'0'.repeat(30)}`})`)
    expect(adjustedPValue.attributes('title')).toBe('Approximate order of magnitude: 10^-30')
  })
})
