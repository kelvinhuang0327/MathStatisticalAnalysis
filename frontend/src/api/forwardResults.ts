import type { components, paths } from './generated/openapi'

export type ForwardResultsResponse =
  paths['/api/forward-results/latest']['get']['responses'][200]['content']['application/json']
export type ForwardResultSource = components['schemas']['ForwardResultSource']
export type ForwardResultsErrorResponse = components['schemas']['ForwardResultsErrorResponse']

export class ForwardResultsRequestError extends Error {
  readonly status: number
  readonly errorCode: string | null

  constructor(message: string, status: number, errorCode: string | null) {
    super(message)
    this.name = 'ForwardResultsRequestError'
    this.status = status
    this.errorCode = errorCode
  }
}

const ENDPOINT = '/api/forward-results/latest'

export async function fetchForwardResults(signal?: AbortSignal): Promise<ForwardResultsResponse> {
  let response: Response
  try {
    response = await fetch(ENDPOINT, { signal })
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') throw error
    throw new ForwardResultsRequestError('目前無法連到前瞻成績服務。', 0, null)
  }

  if (!response.ok) {
    let errorBody: Partial<ForwardResultsErrorResponse> = {}
    try {
      errorBody = (await response.json()) as Partial<ForwardResultsErrorResponse>
    } catch {
      // Keep the fixed fallback message when an error body is not valid JSON.
    }
    throw new ForwardResultsRequestError(
      errorBody.message ?? '目前無法讀取前瞻成績。',
      response.status,
      errorBody.error_code ?? null,
    )
  }

  try {
    return (await response.json()) as ForwardResultsResponse
  } catch {
    throw new ForwardResultsRequestError('前瞻成績回應格式錯誤。', response.status, null)
  }
}
