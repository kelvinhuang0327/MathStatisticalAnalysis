// Generated from contracts/openapi.json. Do not edit by hand.
// OpenAPI 3.1.0; LottoLab API 0.1.0

export interface paths {
  "/api/health": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": Record<string, string>
                                  }
                        }
                }
        }
    }
  "/api/b649/canonical-forecast/current": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649CanonicalForecastCurrentResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649CanonicalForecastApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/b649/native-forecast/current": {
      get: {
          parameters: {
            "query": {
              "target_draw_number": string
              "target_draw_date": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649NativeForecastCurrentResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["B649NativeForecastApiErrorResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["B649NativeForecastApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["B649NativeForecastApiErrorResponse"] | components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649NativeForecastApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649/sealed-084-replays/status": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/b649/sealed-084-replays": {
      get: {
          parameters: {
            "query": {
              "strategy_id"?: string | null
              "strategy_version"?: string | null
              "ticket_count"?: number | null
              "window"?: "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50" | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/strategies": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": Array<components['schemas']["StrategyView"]>
                                  }
                        }
                }
        }
    }
  "/api/v1/strategy-overview": {
      get: {
          parameters: {
            "query": {
              "q"?: string | null
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "lifecycle_status"?: components['schemas']["LifecycleStatus"] | null
              "executable"?: boolean | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["StrategyOverviewResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/experiment-results/ranking-exclusions": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": Record<string, number>
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/experiment-results": {
      get: {
          parameters: {
            "query": {
              "lottery_type"?: string | null
              "window"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": Record<string, unknown>
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/forward-results/latest": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ForwardResultsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ForwardResultsErrorResponse"]
                                  }
                        }
                  500: {
                          content: {
                                    "application/json": components['schemas']["ForwardResultsErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ForwardResultsErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-strategy-inventory": {
      get: {
          parameters: {
            "query": {
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "strategy_id"?: string | null
              "replay_data_status"?: components['schemas']["ReplayDataStatus"] | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayStrategyInventoryResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-research-backtests/record-sources": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchRecordSourcesResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchRecordArchiveErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-research-backtests/records": {
      get: {
          parameters: {
            "query": {
              "source_task_id": string
              "target_draw"?: string | null
              "arm"?: string | null
              "K"?: number | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBacktestRecordsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchRecordArchiveErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchRecordArchiveErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-research-backtests/summary": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardSummaryResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-research-backtests/methods": {
      get: {
          parameters: {
            "query": {
              "limit"?: number
              "offset"?: number
              "method_id"?: string | null
              "research_status"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardMethodsPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-research-backtests/rankings": {
      get: {
          parameters: {
            "query": {
              "cohort": string
              "K": number
              "window": "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
              "prize_metric": string
              "target_draw_set_identity"?: string | null
              "eligible_draws"?: number | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardRankingsPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ResearchBoardApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-multi-ticket-records/summary": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649MultiTicketSummaryResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649MultiTicketApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-multi-ticket-records": {
      get: {
          parameters: {
            "query": {
              "prefix_count": components['schemas']["B649PrefixCount"]
              "window": components['schemas']["B649HistoryWindow"]
              "criterion": components['schemas']["B649SuccessCriterion"]
              "q"?: string | null
              "method_family"?: string | null
              "reproduction_status"?: "BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS" | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649MultiTicketRecordPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649MultiTicketApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/b649-exact-native-records": {
      get: {
          parameters: {
            "query": {
              "ticket_count": components['schemas']["B649ExactNativeTicketCount"]
              "window": components['schemas']["B649HistoryWindow"]
              "q"?: string | null
              "method_family"?: string | null
              "reproduction_status"?: "BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS" | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["B649K5RecordPageResponse"] | components['schemas']["B649ExactNativeRecordPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["B649ExactNativeApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/strategy-evidence": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["StrategyEvidenceResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/strategy-matrix/structural": {
      get: {
          parameters: {
            "query": {
              "lottery"?: components['schemas']["StructuralLottery"] | null
              "method_id"?: components['schemas']["StructuralMethodId"] | null
              "ticket_count"?: components['schemas']["StructuralTicketCount"] | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["StrategyMatrixStructuralResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/layout-win-probability": {
      get: {
          parameters: {
            "query": {
              "lottery": "BIG_LOTTO" | "DAILY_539" | "POWER_LOTTO"
              "ticket_count": number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["LayoutWinProbabilityResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/layout-win-probability/table": {
      get: {
          parameters: {
            "query": {
              "lottery": "BIG_LOTTO" | "DAILY_539" | "POWER_LOTTO"
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["LayoutDecisionTableResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-imports/preview": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawImportPreviewResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-imports/commit": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ImportCommitResultView"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["CommitConflictResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-imports/batch/preview": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["BatchImportPreviewResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["BatchImportValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-imports/batch/commit": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["BatchImportCommitResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["BatchImportValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-sync/manual": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawSyncResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["CommitConflictResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  502: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-sync/missing-scan": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawSyncResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["CommitConflictResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  502: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-sync/backfill": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawSyncResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["CommitConflictResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  502: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draw-sync/scheduled": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawSyncResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["CommitConflictResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  502: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draws": {
      get: {
          parameters: {
            "query": {
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "draw_number"?: string | null
              "date_from"?: string | null
              "date_to"?: string | null
              "page"?: number
              "page_size"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawHistoryResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/draws/{lottery_type}/{draw_number}": {
      get: {
          parameters: {
            "path": {
              "lottery_type": components['schemas']["LotteryType"]
              "draw_number": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["DrawRecordView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/ingestion-runs": {
      get: {
          parameters: {
            "query": {
              "status"?: components['schemas']["IngestionRunStatus"] | null
              "operation_type"?: components['schemas']["IngestionOperationType"] | null
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "source"?: string | null
              "date_from"?: string | null
              "date_to"?: string | null
              "page"?: number
              "page_size"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["IngestionRunPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/ingestion-runs/{run_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["IngestionRunDetailResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/generate-bet": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["GenerateBetResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/live-zone-split-bets": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["LiveZoneSplitResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-results/runs": {
      get: {
          parameters: {
            "query": {
              "limit"?: number
              "offset"?: number
              "lottery_type"?: components['schemas']["HistoricalLotteryType"] | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalRunPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-results/runs/{run_id}/strategies": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "ticket_count": components['schemas']["TicketCount"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalStrategySummaryListResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-results/runs/{run_id}/replay": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "strategy_id": string
              "ticket_count": components['schemas']["TicketCount"]
              "m4plus_only"?: boolean
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalReplayPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-results/portfolios/{portfolio_id}": {
      get: {
          parameters: {
            "path": {
              "portfolio_id": string
            }
            "query": {
              "ticket_count": components['schemas']["TicketCount"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPortfolioView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs": {
      get: {
          parameters: {
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638RunPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/strategies": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638StrategyPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/draws": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638DrawPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/draws/{draw_number}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "draw_number": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638DrawView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/replay": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "strategy_id"?: string | null
              "date_from"?: string | null
              "date_to"?: string | null
              "status"?: "COMPLETE" | "EXCLUDED_INSUFFICIENT_HISTORY" | "EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE" | "FAILED" | "COMPLETE_CAUSAL_REPLAY" | "PRE_ELIGIBILITY" | "SOURCE_NATIVE_TYPED_CLOSURE" | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638ReplayPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/targets/{target_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "target_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638ReplayView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/strategies/{strategy_id}/{strategy_version}/targets/{draw_number}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "strategy_id": string
              "strategy_version": string
              "draw_number": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638ReplayView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/metrics": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "strategy_id"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638MetricsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/runs/{run_id}/rankings": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638RankingPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/all23-runs/{run_id}/rankings": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638RankingPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/current-runs/{run_id}/rankings": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["P638CurrentRankingPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-analytics/rankings": {
      get: {
          parameters: {
            "query": {
              "top_k"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixRankingsResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-analytics/strategies": {
      get: {
          parameters: {
            "query": {
              "prefix_count": components['schemas']["OverviewPrefixCount"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategyOverviewResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-analytics/strategies/{strategy_id}/{strategy_version}/{replicate}/replay": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "prefix_count": components['schemas']["ReplayPrefixCount"]
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixReplayPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows": {
      get: {
          parameters: {
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategySuccessWindowPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/random-null-baseline": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
              "window_kind": components['schemas']["WindowKind"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalSuccessRandomBaselineResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/research-qualification": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": Array<string>
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalSuccessResearchQualificationResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/research-qualification/random-baseline-evidence": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": Array<string>
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalSuccessQualificationRandomBaselineEvidenceResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts/multi-import-concordance-census": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": Array<string>
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixMultiImportConcordanceCensusResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts/cross-import-concordance": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "left_import_identity_sha256": string
              "right_import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixCrossImportConcordanceResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts/recent-50-stability-audit": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixRecentStabilityAuditResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts/temporal-holdout": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixTemporalHoldoutResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts/diagnostics": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/feature-cohorts": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategyFeatureCohortResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
              "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
              "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategySuccessWindowResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/historical-prefix-success-windows/strategies/{strategy_id}/{strategy_version}/{replicate}/matrix": {
      get: {
          parameters: {
            "path": {
              "strategy_id": string
              "strategy_version": string
              "replicate": number
            }
            "query": {
              "import_identity_sha256": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["HistoricalPrefixStrategySuccessMatrixResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-rankings/optimal": {
      get: {
          parameters: {
            "query": {
              "scoring_artifact_sha256": string
              "top_k"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayPortfolioRankingResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-scoring/{scoring_artifact_payload_sha256}": {
      get: {
          parameters: {
            "path": {
              "scoring_artifact_payload_sha256": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayScoringRunResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-scoring/{scoring_artifact_payload_sha256}/predictions": {
      get: {
          parameters: {
            "path": {
              "scoring_artifact_payload_sha256": string
            }
            "query": {
              "target_draw"?: string | null
              "strategy_id"?: string | null
              "status"?: string | null
              "tier"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": Array<components['schemas']["ReplayScoredPredictionView"]>
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-scoring/{scoring_artifact_payload_sha256}/strategy-aggregates": {
      get: {
          parameters: {
            "path": {
              "scoring_artifact_payload_sha256": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": Array<components['schemas']["ReplayStrategyAggregateView"]>
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-scoring/{scoring_artifact_payload_sha256}/overall-aggregate": {
      get: {
          parameters: {
            "path": {
              "scoring_artifact_payload_sha256": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayOverallAggregateResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/research/backtests/draw-events": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/research/backtests/strategies": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/research/backtests/rankings": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/research/backtests/scores": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/research/backtests/identity-crosswalk": {
      get: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-execution": {
      post: {
          parameters: Record<string, never>
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayExecutionResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/official-ranking": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "window"?: "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
              "include_excluded"?: boolean
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["OfficialRankingResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/official-ranking/readonly-preview": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "window"?: "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
              "include_excluded"?: boolean
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["OfficialRankingResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/strategy-runs": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "strategy_id": string
              "strategy_version"?: string | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillStrategyRunsPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/strategies": {
      get: {
          parameters: {
            "query": {
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "q"?: string | null
              "lifecycle_status"?: string | null
              "data_status"?: components['schemas']["ReplayDataStatus"] | null
              "limit"?: number
              "cursor"?: string | null
              "run_id"?: string | null
              "strategy_id"?: string | null
              "strategy_version"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillStrategyPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/research-main-three-summary": {
      get: {
          parameters: {
            "query": {
              "run_id": string
              "strategy_id": string
              "strategy_version"?: string | null
              "from_date"?: string | null
              "to_date"?: string | null
              "period"?: string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayMainThreeSummaryView"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/uniform-eight-reference": {
      get: {
          parameters: {
            "query": {
              "strategy_id": string
              "run_id"?: string | null
              "from_date"?: string | null
              "to_date"?: string | null
              "period"?: string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayUniformEightSummaryView"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/k3-comparison": {
      get: {
          parameters: {
            "query": {
              "strategy": "optimizer" | "ecp"
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["K3ComparisonResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  409: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/predictions": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "run_id"?: string | null
              "strategy_id"?: string | null
              "strategy_version"?: string | null
              "from_date"?: string | null
              "to_date"?: string | null
              "period"?: string
              "limit"?: number
              "cursor"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillPredictionPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/coverage/summary": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "run_id"?: string | null
              "strategy_id"?: string | null
              "from_date"?: string | null
              "to_date"?: string | null
              "period"?: string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillCoverageSummaryResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/coverage": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "run_id"?: string | null
              "strategy_id"?: string | null
              "from_date"?: string | null
              "to_date"?: string | null
              "period"?: string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillCoverageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                  504: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/coverage/scan": {
      get: {
          parameters: {
            "query": {
              "lottery_type": components['schemas']["LotteryType"]
              "start_date": string
              "end_date": string
              "strategy_id": Array<string>
              "strategy_version": Array<string>
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/results": {
      get: {
          parameters: {
            "query": {
              "run_id"?: string | null
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "strategy_id"?: string | null
              "start_date"?: string | null
              "end_date"?: string | null
              "target_draw_id"?: string | null
              "execution_status"?: components['schemas']["ReplayCellStatus"] | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/runs": {
      get: {
          parameters: {
            "query": {
              "lottery_type"?: components['schemas']["LotteryType"] | null
              "limit"?: number
              "cursor"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["ReplayBackfillRunListResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/replay-backfill/runs/{run_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": unknown
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"] | components['schemas']["ReplayBackfillErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs": {
      get: {
          parameters: {
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539RunPageResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/strategies": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539StrategyPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/draws": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539DrawPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/draws/{draw_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "draw_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539DrawView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/replay": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "strategy_id"?: string | null
              "date_from"?: string | null
              "date_to"?: string | null
              "status"?: "SUCCESS" | "FAILED" | "COMPLETE_CAUSAL_REPLAY" | "PRE_ELIGIBILITY" | null
              "limit"?: number
              "offset"?: number
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539ReplayPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/targets/{target_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "target_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539ReplayView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/strategies/{strategy_id}/{strategy_version}/targets/{draw_id}": {
      get: {
          parameters: {
            "path": {
              "run_id": string
              "strategy_id": string
              "strategy_version": string
              "draw_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539ReplayView"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/metrics": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "strategy_id"?: string | null
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539MetricsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/rankings": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539RankingPageResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/coverage": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["T539CoverageLedgerResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/t539-historical/runs/{run_id}/success-windows": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "exact"?: boolean
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["MultiWindowSuccessWindowsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
  "/api/v1/p638-historical/current-runs/{run_id}/success-windows": {
      get: {
          parameters: {
            "path": {
              "run_id": string
            }
            "query": {
              "exact"?: boolean
            }
          }
          responses: {
                  200: {
                          content: {
                                    "application/json": components['schemas']["MultiWindowSuccessWindowsResponse"]
                                  }
                        }
                  404: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                  422: {
                          content: {
                                    "application/json": components['schemas']["ApiValidationErrorResponse"]
                                  }
                        }
                  503: {
                          content: {
                                    "application/json": components['schemas']["ApiErrorResponse"]
                                  }
                        }
                }
        }
    }
}

export interface components {
  schemas: {
    "ApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "ApiValidationErrorResponse": {
          "error_code": string
          "message": string
          "preview"?: components['schemas']["DrawImportPreviewResponse"] | null
          "fields"?: Array<components['schemas']["RequestValidationIssueView"]>
        }
    "B649CanonicalForecastApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649CanonicalForecastCurrentResponse": {
          "status": string
          "authority": string
          "current_target": components['schemas']["B649CanonicalForecastTarget"]
          "consensus_numbers": Array<number>
          "source_stream_count": number
          "k5_tickets": Array<components['schemas']["B649CanonicalForecastTicket"]>
          "k10_tickets": Array<components['schemas']["B649CanonicalForecastTicket"]>
          "k20_tickets": Array<components['schemas']["B649CanonicalForecastTicket"]>
          "forecast_actual_sha256": string
          "forecast_method_id": string
          "forecast_method_version": string
          "portfolio_actual_sha256": string
          "portfolio_method_id": string
          "portfolio_method_version": string
          "k5_official_any_prize_probability": string
          "k10_official_any_prize_probability": string
          "k20_official_any_prize_probability": string
        }
    "B649CanonicalForecastTarget": {
          "draw_number": string
          "draw_date": string
          "scheduled_at": string
        }
    "B649CanonicalForecastTicket": {
          "ticket_position": number
          "predicted_numbers": Array<number>
        }
    "B649ExactNativeApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649ExactNativeRecordPageResponse": {
          "items": Array<components['schemas']["B649ExactNativeRecordView"] | components['schemas']["B649K10Record"]>
          "total": number
          "limit": number
          "offset": number
          "ticket_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": string
          "research_disclaimer": string
          "selection_end_draw_id": string
          "hidden_record_count": number
        }
    "B649ExactNativeRecordView": {
          "strategy_id": string
          "strategy_version": string
          "legacy_method_id": string
          "source_path": string
          "method_family": string
          "reproduction_status": "BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS"
          "duplicate_alias_target": string | null
          "ticket_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": string
          "metric_status": "AVAILABLE" | "UNAVAILABLE"
          "rankable": boolean
          "unavailable_reason": string | null
          "metrics_unavailable_reason": string | null
          "unranked_reason": string | null
          "official_any_prize_count": number | null
          "official_any_prize_rate": string | null
          "official_random_baseline_probability": string | null
          "official_random_baseline_delta": string | null
          "coverage": string | null
          "official_prize_counts": components['schemas']["B649OfficialPrizeCountsView"] | null
          "no_prize_count": number | null
          "available_observation_count": number | null
          "effective_backtest_draw_count": number | null
          "successful_observation_count": number | null
          "window_available_draws": number | null
          "window_requested_draws": number | null
          "window_complete": boolean | null
          "native_ticket_count_classification": string | null
          "authority_mode": string | null
          "catalog_sha256": string
          "official_rank"?: null
        }
    "B649ExactNativeTicketCount": 2 | 3 | 5 | 10
    "B649HistoryWindow": "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
    "B649K10Provenance": {
          "authority_head": string
          "authority_tree": string
          "manifest_locator": string
          "sealed_manifest_sha256": string
          "target_evidence_sha256": string
          "source_ranking_locator": string
          "source_ranking_sha256": string
          "run_id": string
          "lottery": string
          "k": number
          "cutoff": string
          "cutoff_label": string
          "evidence_record_count": number
          "consumer_record_count": number
          "strategy_universe": Array<string>
          "producer_universe_fingerprint": string
          "producer_catalog_fingerprint": string
          "consumer_catalog_sha256": string
        }
    "B649K10Record": {
          "strategy_id": string
          "strategy_version": string
          "display_name": string
          "native_ticket_count": number
          "metric_status": "AVAILABLE" | "UNAVAILABLE"
          "rank": number | null
          "official_rank": number | null
          "position": null
          "source_order": number
          "official_any_prize_rate": string | null
          "official_any_prize_numerator": number | null
          "official_any_prize_denominator": number | null
          "official_random_baseline": string | null
          "baseline_delta": string | null
          "coverage": string | null
          "evaluated_draws": number | null
          "requested_draws": number
          "first_evaluated_draw": string | null
          "last_evaluated_draw": string | null
          "best_prize_counts": Record<string, number> | null
          "replay_status_counts": Record<string, number>
          "typed_replay_failures_count": number
          "unranked_reason": string | null
          "unavailable_reason": string | null
          "ticket_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": string
          "catalog_strategy_version": string
          "legacy_method_id": string
          "source_path": string
          "method_family": string
          "reproduction_status": components['schemas']["ReproductionStatus"]
          "duplicate_alias_target": string | null
          "provenance": components['schemas']["B649K10Provenance"]
          "window_boundary": components['schemas']["B649K10WindowBoundary"]
        }
    "B649K10WindowBoundary": {
          "first_target": string
          "first_target_date": string
          "last_target": string
          "last_target_date": string
          "observations_required": number
        }
    "B649K5Provenance": {
          "authority_head": string
          "authority_tree": string
          "manifest_locator": string
          "sealed_manifest_sha256": string
          "target_evidence_sha256": string
          "source_ranking_locator": string
          "source_ranking_sha256": string
          "run_id": string
          "lottery": string
          "k": number
          "cutoff": string
          "cutoff_label": string
          "evidence_record_count": number
          "consumer_record_count": number
          "strategy_universe": Array<string>
          "producer_universe_fingerprint": string
          "producer_catalog_fingerprint": string
          "consumer_catalog_sha256": string
          "authority_schema": string
          "source_ranking_schema": string
          "source_ranking_run_id": string
          "target_evidence_locator": string
          "sealed_manifest_k_values": Array<number>
          "target_evidence_k_values": Array<number>
          "source_ranking_k_values": Array<number>
          "target_evidence_total_row_count": number
        }
    "B649K5Record": {
          "strategy_id": string
          "strategy_version": string
          "display_name": string
          "native_ticket_count": number
          "metric_status": "AVAILABLE" | "UNAVAILABLE"
          "rank": number | null
          "official_rank": number | null
          "position": number | null
          "source_order": number
          "official_any_prize_rate": string | null
          "official_any_prize_numerator": number | null
          "official_any_prize_denominator": number | null
          "official_random_baseline": string | null
          "baseline_delta": string | null
          "coverage": string | null
          "evaluated_draws": number | null
          "requested_draws": number
          "first_evaluated_draw": string | null
          "last_evaluated_draw": string | null
          "best_prize_counts": Record<string, number> | null
          "replay_status_counts": Record<string, number>
          "typed_replay_failures_count": number
          "metric_unavailable_reason": string | null
          "ticket_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": string
          "catalog_strategy_version": string | null
          "legacy_method_id": string | null
          "source_path": string | null
          "method_family": string | null
          "reproduction_status": components['schemas']["ReproductionStatus"] | null
          "duplicate_alias_target": string | null
          "provenance": components['schemas']["B649K5Provenance"]
          "window_boundary": components['schemas']["B649K5WindowBoundary"]
        }
    "B649K5RecordPageResponse": {
          "items": Array<components['schemas']["B649K5Record"]>
          "total": number
          "limit": number
          "offset": number
          "ticket_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": string
          "research_disclaimer": string
          "selection_end_draw_id": string
          "hidden_record_count": number
          "projection_sha256": string
          "provenance": components['schemas']["B649K5Provenance"] | null
          "window_boundary": components['schemas']["B649K5WindowBoundary"] | null
          "ties": Array<components['schemas']["B649K5Tie"]>
        }
    "B649K5Tie": {
          "rank": number
          "strategy_id": string
        }
    "B649K5WindowBoundary": {
          "first_target": string
          "first_target_date": string
          "last_target": string
          "last_target_date": string
          "observations_required": number
        }
    "B649MultiTicketApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649MultiTicketRecordPageResponse": {
          "items": Array<components['schemas']["B649MultiTicketRecordView"]>
          "total": number
          "limit": number
          "offset": number
          "prefix_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": components['schemas']["B649SuccessCriterion"]
          "research_disclaimer": string
          "selection_end_draw_id": string
          "hidden_record_count": number
        }
    "B649MultiTicketRecordView": {
          "strategy_id": string
          "strategy_version": string
          "legacy_method_id": string
          "source_path": string
          "method_family": string
          "reproduction_status": "BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS"
          "duplicate_alias_target": string | null
          "prefix_count": number
          "window": components['schemas']["B649HistoryWindow"]
          "criterion": components['schemas']["B649SuccessCriterion"]
          "rank": number | null
          "official_rank": number | null
          "official_any_prize_count": number | null
          "official_any_prize_rate": string | null
          "official_random_baseline_probability": string | null
          "official_random_baseline_delta": string | null
          "unranked_reason": string | null
          "success_count": number | null
          "effective_backtest_draw_count": number | null
          "successful_execution_count": number | null
          "historical_success_rate": string | null
          "random_baseline_success_rate": string | null
          "random_baseline_rate_difference": string | null
          "coverage": string | null
          "window_available_draws": number | null
          "window_requested_draws": number | null
          "window_complete": boolean | null
          "official_prize_counts": components['schemas']["B649OfficialPrizeCountsView"] | null
          "no_prize_count": number | null
          "report_sha256": string | null
          "report_file_sha256": string | null
          "catalog_sha256": string
          "authority_mode": string | null
          "metrics_unavailable_reason": string | null
        }
    "B649MultiTicketSummaryResponse": {
          "progress": components['schemas']["B649ResearchProgressView"]
          "prefix_counts": Array<number>
          "windows": Array<components['schemas']["B649HistoryWindow"]>
          "success_criteria": Array<components['schemas']["B649SuccessCriterion"]>
          "method_families": Array<string>
          "reproduction_statuses": Array<"BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS">
          "catalog_sha256": string
          "records_available": boolean
          "projection_sha256": string | null
          "source_report_count": number | null
          "metrics_available_strategy_count": number | null
          "metrics_unavailable_strategy_count": number | null
          "primary_ranking_criterion": string
          "research_disclaimer": string
          "selection_end_draw_id": string | null
          "hidden_record_count": number
        }
    "B649NativeForecastApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649NativeForecastCurrentResponse": {
          "scope": components['schemas']["B649NativeForecastScope"]
          "request_identity": components['schemas']["B649NativeForecastRequestIdentity"]
          "payload": Record<string, unknown>
        }
    "B649NativeForecastRequestIdentity": {
          "request_id": string
          "request_sha256": string
          "version": number
          "run_id": string
          "payload_sha256": string
          "generation_started_at": string
          "generation_finished_at": string
          "committed_at": string
        }
    "B649NativeForecastScope": {
          "lottery_type": string
          "target_draw_number": string
          "target_draw_date": string
          "forecast_stream_id": string
          "forecast_stream_version": string
        }
    "B649OfficialPrizeCountsView": {
          "first": number
          "second": number
          "third": number
          "fourth": number
          "fifth": number
          "sixth": number
          "seventh": number
          "general": number
        }
    "B649PrefixCount": 5 | 10 | 15 | 20
    "B649ResearchBacktestRecordView": {
          "source_task_id": string
          "source_record_identity": string
          "target_draw": string | null
          "arm_or_method_identity": string | null
          "K": number | null
          "predicted_tickets": unknown
          "actual_main_numbers": unknown
          "actual_special_number": unknown
          "official_prize_result": Record<string, unknown>
          "any_official_prize": boolean | null
          "execution_status": string | null
          "original_source_sha256": string
          "null_reasons": Record<string, string>
        }
    "B649ResearchBacktestRecordsResponse": {
          "source_task_id": string
          "total": number
          "limit": number
          "offset": number
          "items": Array<components['schemas']["B649ResearchBacktestRecordView"]>
        }
    "B649ResearchBoardApiErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649ResearchBoardMethodView": {
          "method_id": string
          "method_version": string
          "method_family": string
          "source_identity": Record<string, unknown> | string
          "task_id": string
          "evaluation_cohort": string
          "history_window": string
          "K": number | null
          "official_prize_metric": string
          "successful_draws": number | null
          "eligible_draws": number | null
          "success_rate": string | null
          "baseline_identity": string
          "baseline_success_rate": string | null
          "paired_difference": string | null
          "research_status": string
          "original_advance_decision": string
          "artifact_locator": string
          "artifact_sha256": string
          "backtest_artifact_locator": string
          "backtest_artifact_sha256": string
          "metrics_availability": string
          "metrics_unavailable_reason": string
          "shared_output_identity": string
          "method_type": string
          "auxiliary_statistics_json": Record<string, unknown>
          "arm_identity": string
          "lottery_type": string
          "window": string
          "prize_metric": string
          "wins": number | null
          "baseline_rate": string | null
          "delta_percentage_points": string | null
          "research_class": string
          "target_draw_set_identity": string
          "comparison_rank": number | null
          "comparison_group_id": string
          "comparison_status": string
          "original_board_metrics_availability": string
          "original_board_metrics_unavailable_reason": string
          "board_original_advance_decision": string
          "source_identity_chain": Array<Record<string, unknown> | string>
          "source_shared_output_identities": Array<string>
          "source_lineage": Array<Record<string, string>>
          "source_record_id": string
          "source_inventory_json": Record<string, unknown>
          "owner_long_rank": string
          "owner_middle_rank": string
          "owner_short_rank": string
          "owner_selected": string
          "owner_reason": string
        }
    "B649ResearchBoardMethodsPageResponse": {
          "items": Array<components['schemas']["B649ResearchBoardMethodView"]>
          "total": number
          "limit": number
          "offset": number
        }
    "B649ResearchBoardRankingView": {
          "method_id": string
          "method_version": string
          "arm_identity": string
          "method_family": string
          "task_id": string
          "source_identity": Record<string, unknown> | string
          "source_identity_chain": Array<Record<string, unknown> | string>
          "lottery_type": string
          "evaluation_cohort": string
          "target_draw_set_identity": string
          "window": "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
          "K": number
          "prize_metric": string
          "wins": number
          "eligible_draws": number
          "success_rate": string
          "comparison_rank": number
          "rank_basis_identity_count": number
          "shared_output_identity": string
          "source_shared_output_identities": Array<string>
          "baseline_identity": string
          "baseline_rate": string | null
          "delta_percentage_points": string | null
          "research_status": string
          "research_class": string
          "original_advance_decision": string
          "original_board_metrics_availability": string
          "original_board_metrics_unavailable_reason": string
          "board_original_advance_decision": string
          "comparison_status": string
          "comparison_notes": string
          "artifact_locator": string
          "artifact_sha256": string
          "source_rank": number | null
          "source_lineage": Array<Record<string, string>>
        }
    "B649ResearchBoardRankingsPageResponse": {
          "items": Array<components['schemas']["B649ResearchBoardRankingView"]>
          "total": number
          "limit": number
          "offset": number
          "cohort": string
          "K": number
          "window": "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
          "prize_metric": string
          "target_draw_set_identity": string | null
          "eligible_draws": number | null
          "comparison_group_count": number
        }
    "B649ResearchBoardSummaryResponse": {
          "source_task_id": string
          "source_authority_commit": string
          "observed_checkout_head": string
          "source_manifest_sha256": string
          "method_version_count": number
          "inventory_count": number
          "ranking_count": number
          "metrics_availability_counts": Record<string, number>
          "research_status_counts": Record<string, number>
          "unavailable_count": number
          "not_applicable_count": number
          "comparable_group_count": number
          "duplicate_output_groups": number
          "windows": Array<"FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50">
          "K_values": Array<number>
          "prize_metrics": Array<string>
          "cohorts": Array<string>
          "comparison_group_count": number
        }
    "B649ResearchProgressView": {
          "total_strategy_count": number
          "reproduced_count": number
          "backtested_count": number
          "closed_count": number
          "duplicate_alias_count": number
          "owner_decision_required_count": number
          "uncompleted_count": number
        }
    "B649ResearchRecordArchiveErrorResponse": {
          "error_code": string
          "message": string
        }
    "B649ResearchRecordSourceView": {
          "source_task_id": string
          "record_count": number
          "research_class": string
          "artifact_sha256": string
          "availability_status": string
        }
    "B649ResearchRecordSourcesResponse": {
          "items": Array<components['schemas']["B649ResearchRecordSourceView"]>
        }
    "B649SuccessCriterion": "M3_PLUS" | "M4_PLUS" | "M5_PLUS" | "M6" | "M2_PLUS_SPECIAL" | "M3_PLUS_SPECIAL" | "M4_PLUS_SPECIAL" | "M5_PLUS_SPECIAL"
    "BatchImportCommitRequest": {
          "files": Array<components['schemas']["BatchImportFileRequest"]>
          "expected_manifest_sha256": string
          "parser_version": string
        }
    "BatchImportCommitResponse": {
          "run_id": string | null
          "status": "SUCCESS" | "PARTIAL_SUCCESS" | "FAILED"
          "manifest_sha256": string
          "summary": components['schemas']["BatchImportSummaryView"]
          "files": Array<components['schemas']["BatchImportFileView"]>
          "completed_at": string
          "error_summary": string | null
          "run_ids": Array<string>
          "committed_chunks": number
          "failed_chunks": number
        }
    "BatchImportFileRequest": {
          "filename": string
          "content_base64": string
        }
    "BatchImportFileView": {
          "source_filename": string
          "source_locator": string
          "source_sha256": string
          "status": components['schemas']["ImportFileStatus"]
          "lottery_type": components['schemas']["LotteryType"] | null
          "discovered_rows": number
          "accepted_rows": number
          "excluded_rows": number
          "duplicate_rows": number
          "conflict_rows": number
          "failed_rows": number
          "imported_rows": number
          "issues": Array<components['schemas']["BatchImportIssueView"]>
        }
    "BatchImportIssueView": {
          "code": string
          "message": string
          "row_number": number | null
          "member_name": string | null
        }
    "BatchImportPreviewRequest": {
          "files": Array<components['schemas']["BatchImportFileRequest"]>
          "declared_parser_version"?: string | null
        }
    "BatchImportPreviewResponse": {
          "source_filename": string
          "is_valid": boolean
          "manifest_sha256": string
          "parser_version": string
          "files": Array<components['schemas']["BatchImportFileView"]>
          "summary": components['schemas']["BatchImportSummaryView"]
          "normalized_preview": Array<components['schemas']["NormalizedDrawPreviewView"]>
          "preview_truncated": boolean
        }
    "BatchImportSummaryView": {
          "discovered_files": number
          "accepted_files": number
          "excluded_files": number
          "parsed_rows": number
          "accepted_rows": number
          "excluded_rows": number
          "duplicate_rows": number
          "conflict_rows": number
          "imported_rows": number
          "failed_rows": number
        }
    "BatchImportValidationErrorResponse": {
          "error_code": string
          "message": string
          "preview"?: components['schemas']["BatchImportPreviewResponse"] | null
          "fields"?: Array<components['schemas']["RequestValidationIssueView"]>
        }
    "CommitConflictResponse": {
          "error_code": string
          "message": string
          "result": components['schemas']["ImportCommitResultView"] | null
        }
    "ConflictPolicy": "REJECT"
    "D3AvailabilityBlock": {
          "status": components['schemas']["D3AvailabilityStatus"]
          "value": string | string
          "definition": components['schemas']["D3DefinitionView"]
        }
    "D3AvailabilityStatus": "RESERVED_UNAVAILABLE" | "DEFINITION_MISSING" | "EVIDENCE_MISSING" | "VALUE_UNVERIFIED" | "VALUE_PRESENT" | "STALE" | "INCOMPATIBLE"
    "D3DefinitionView": {
          "metric_id": string
          "metric_version": string
          "schema_id": string
          "schema_version": string
          "formula_status": string
          "direction": string
          "aggregation": string
          "sample_unit": string
          "decimal_scale": number
          "rounding_mode": string
          "unit": string
          "definition_prose": string
          "authority_path": string
        }
    "DefinitionAvailabilityStatus": "DEFINITION_AVAILABLE" | "DEFINITION_UNAVAILABLE"
    "DrawHistoryResponse": {
          "records": Array<components['schemas']["DrawRecordView"]>
          "page": number
          "page_size": number
          "total_count": number
          "total_pages": number
          "sort": Array<string>
        }
    "DrawImportCommitRequest": {
          "filename": string
          "csv_text": string
          "expected_sha256": string
          "parser_version": string
          "conflict_policy": components['schemas']["ConflictPolicy"]
        }
    "DrawImportErrorView": {
          "code": string
          "message": string
          "row_number": number | null
          "field": string | null
        }
    "DrawImportPreviewRequest": {
          "filename": string
          "csv_text": string
          "declared_parser_version"?: string | null
        }
    "DrawImportPreviewResponse": {
          "filename": string
          "is_valid": boolean
          "content_sha256": string
          "parser_version": string
          "supported_lottery_types": Array<components['schemas']["LotteryType"]>
          "total_rows": number
          "valid_rows": number
          "blank_rows": number
          "duplicate_rows": number
          "conflict_rows_inside_input": number
          "validation_error_count": number
          "ignored_columns": Array<string>
          "normalized_preview": Array<components['schemas']["NormalizedDrawPreviewView"]>
          "validation_errors": Array<components['schemas']["DrawImportErrorView"]>
          "preview_truncated": boolean
          "errors_truncated": boolean
        }
    "DrawRecordView": {
          "lottery_type": components['schemas']["LotteryType"]
          "draw_number": string
          "draw_date": string
          "main_numbers": Array<number>
          "special_numbers": Array<number>
          "source_name": string | null
          "source_reference": string | null
          "ingestion_run_id": string
          "created_at": string
          "updated_at": string
        }
    "DrawSyncRequestView": {
          "lottery_type": components['schemas']["LotteryType"]
          "date_from": string
          "date_to": string
        }
    "DrawSyncResponse": {
          "operation_type": components['schemas']["IngestionOperationType"]
          "provider": string
          "requested_start": string
          "requested_end": string
          "resolved_start": string | null
          "resolved_end": string | null
          "fetched_count": number
          "result": components['schemas']["ImportCommitResultView"]
        }
    "EvidenceRegistrationStatus": "CANONICAL_EVIDENCE_REGISTERED" | "CANONICAL_EVIDENCE_MISSING"
    "EvidenceStatus": "DESCRIPTIVE_ONLY" | "HISTORICAL_OOS_VERIFIED" | "CROSS_GAME_VERIFIED" | "SHADOW_CAPTURE" | "PRODUCTION_ELIGIBLE" | "REJECTED" | "NOT_READY"
    "EvidenceVerificationStatus": "EVIDENCE_VERIFIED" | "EVIDENCE_DECLARED_NOT_RECOMPUTED" | "EVIDENCE_STALE" | "EVIDENCE_INCOMPATIBLE" | "EVIDENCE_MISSING"
    "ExactRatioView": {
          "numerator": number
          "denominator": number
          "is_available": boolean
        }
    "ExactRationalView": {
          "numerator": string | null
          "denominator": string | null
          "decimal_18": string
        }
    "ForwardResultSource": {
          "source_id": string
          "title": string
          "columns": Array<string>
          "rows": Array<Array<string>>
          "error"?: string | null
          "notes"?: Array<string>
        }
    "ForwardResultsErrorResponse": {
          "error_code": string
          "message": string
        }
    "ForwardResultsResponse": {
          "schema_version": number
          "generated_at": string
          "run_mode": "preview" | "registered"
          "disclaimer": string
          "draw_through": Record<string, string>
          "sources": Array<components['schemas']["ForwardResultSource"]>
        }
    "GenerateBetHistoryRow": {
          "draw": string
          "date": string
          "numbers": Array<number>
          "special_number"?: number | null
        }
    "GenerateBetRequest": {
          "strategy_id": string
          "seed": number
          "history": Array<components['schemas']["GenerateBetHistoryRow"]>
        }
    "GenerateBetResponse": {
          "strategy_id": string
          "lottery_type": components['schemas']["LotteryType"]
          "seed": number
          "status": components['schemas']["GenerateOneBetStatus"]
          "numbers": Array<number> | null
          "reason_code": components['schemas']["GenerateOneBetReason"] | null
        }
    "GenerateLiveZoneSplitBetsReason": "INVALID_NUM_BETS" | "MALFORMED_OUTPUT" | "EXECUTION_ERROR"
    "GenerateLiveZoneSplitBetsStatus": "OK" | "INVALID_REQUEST" | "INVALID_OUTPUT" | "EXECUTION_ERROR"
    "GenerateOneBetReason": "REJECTED_BY_STRATEGY" | "INSUFFICIENT_HISTORY" | "UNKNOWN_STRATEGY" | "ADAPTER_NOT_INJECTED" | "UNSUPPORTED_LOTTERY_TYPE" | "INVALID_OUTPUT" | "REPLAY_ERROR" | "STRATEGY_IS_PORTFOLIO"
    "GenerateOneBetStatus": "OK" | "REJECTED" | "INSUFFICIENT_HISTORY" | "STRATEGY_UNAVAILABLE" | "INVALID_OUTPUT" | "REPLAY_ERROR" | "WRONG_RESPONSE_PATH"
    "HistoricalDrawIdentityView": {
          "draw_number": string
          "draw_date": string
          "main_numbers": Array<number>
          "special_numbers": Array<number>
          "draw_sha256": string
        }
    "HistoricalLotteryType": "DAILY_539" | "BIG_LOTTO" | "POWER_LOTTO"
    "HistoricalPerDrawPrefixMetricsView": {
          "identity": components['schemas']["HistoricalPrefixStrategyIdentityView"]
          "prefix_count": number
          "prefix_ticket_count": number
          "included_ticket_positions": Array<number>
          "best_single_main_hit_count": number
          "best_single_ticket_position": number
          "total_main_hit_count": number
          "portfolio_success": boolean
          "m3plus": boolean
          "m4plus": boolean
          "m5plus": boolean
          "m6": boolean
          "special_hit": boolean
          "special_hit_ticket_count": number
          "winning_ticket_count": number
          "no_prize_ticket_count": number
          "first_prize_ticket_count": number
          "second_prize_ticket_count": number
          "third_prize_ticket_count": number
          "fourth_prize_ticket_count": number
          "fifth_prize_ticket_count": number
          "sixth_prize_ticket_count": number
          "seventh_prize_ticket_count": number
          "general_prize_ticket_count": number
          "strongest_winning_tier": string
          "target": components['schemas']["HistoricalPrefixDrawIdentityView"]
          "cutoff": components['schemas']["HistoricalPrefixDrawIdentityView"]
        }
    "HistoricalPortfolioView": {
          "portfolio_id": string
          "run_id": string
          "strategy_snapshot_id": string
          "strategy_id": string
          "effective_strategy_id": string
          "strategy_version": string
          "replicate": number
          "constructor_identifier": string
          "source_record_locator": string | null
          "portfolio_sha256": string
          "prefix10_sha256": string
          "prefix15_sha256": string
          "target_draw": components['schemas']["HistoricalDrawIdentityView"]
          "cutoff_draw": components['schemas']["HistoricalDrawIdentityView"]
          "requested_ticket_count": number
          "m4plus": boolean
          "tickets": Array<components['schemas']["HistoricalTicketView"]>
        }
    "HistoricalPrefixConfirmationOverlapRelation": "DISJOINT" | "PARTIAL_OVERLAP" | "IDENTICAL"
    "HistoricalPrefixConfirmationTargetOverlapView": {
          "left_confirmation_target_count": number
          "right_confirmation_target_count": number
          "overlap_count": number
          "left_only_count": number
          "right_only_count": number
          "relation": components['schemas']["HistoricalPrefixConfirmationOverlapRelation"]
        }
    "HistoricalPrefixCrossImportCohortComparisonView": {
          "cohort_index": number
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "left_confirmation_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "right_confirmation_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "effect_change": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relationship": components['schemas']["HistoricalPrefixTemporalHoldoutRelationship"]
        }
    "HistoricalPrefixCrossImportConcordanceResponse": {
          "metadata": components['schemas']["HistoricalPrefixCrossImportMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "pair_status": components['schemas']["HistoricalPrefixCrossImportPairStatus"]
          "left_holdout_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
          "right_holdout_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
          "confirmation_target_overlap": components['schemas']["HistoricalPrefixConfirmationTargetOverlapView"] | null
          "comparisons": Array<components['schemas']["HistoricalPrefixCrossImportCohortComparisonView"]>
        }
    "HistoricalPrefixCrossImportMetadataView": {
          "left": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "right": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "same_dataset_sha256": boolean
          "same_source_artifact_sha256": boolean
        }
    "HistoricalPrefixCrossImportPairStatus": "COMPLETE" | "LEFT_NOT_READY" | "RIGHT_NOT_READY" | "BOTH_NOT_READY"
    "HistoricalPrefixDrawIdentityView": {
          "draw_number": number
          "draw_date": string
          "draw_sha256": string
        }
    "HistoricalPrefixExactProbabilityView": {
          "numerator": string
          "denominator": string
        }
    "HistoricalPrefixExactSuccessRateView": {
          "numerator": number
          "denominator": number
          "available": boolean
        }
    "HistoricalPrefixFeatureCohortDiagnosticView": {
          "cohort_index": number
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "test_status": components['schemas']["HistoricalPrefixFeatureCohortTestStatus"]
          "cohort_counts": components['schemas']["HistoricalPrefixOutcomeCountsView"]
          "outside_counts": components['schemas']["HistoricalPrefixOutcomeCountsView"]
          "cohort_success_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "outside_success_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "risk_difference": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relation_vs_outside": components['schemas']["HistoricalPrefixRateRelation"]
          "raw_p_value": components['schemas']["HistoricalPrefixExactProbabilityView"]
          "adjusted_p_value": components['schemas']["HistoricalPrefixExactProbabilityView"]
          "first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
        }
    "HistoricalPrefixFeatureCohortTestStatus": "TESTED" | "NOT_TESTABLE_EMPTY_COHORT" | "NOT_TESTABLE_EMPTY_COMPLEMENT" | "NOT_TESTABLE_NO_OUTCOME_VARIATION"
    "HistoricalPrefixFeatureCohortView": {
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "observation_count": number
          "success_count": number
          "failure_count": number
          "success_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "delta_vs_baseline": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relation_vs_baseline": components['schemas']["HistoricalPrefixRateRelation"]
          "first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
        }
    "HistoricalPrefixFeatureRelationTripleView": {
          "long_to_medium": components['schemas']["HistoricalPrefixRateRelation"]
          "medium_to_short": components['schemas']["HistoricalPrefixRateRelation"]
          "long_to_short": components['schemas']["HistoricalPrefixRateRelation"]
        }
    "HistoricalPrefixMetadataView": {
          "result_schema_version": string
          "source_import_identity_sha256": string
          "source_manifest_sha256": string
          "source_artifact_sha256": string
          "dataset_identity": string
          "dataset_sha256": string
          "lottery_type": string
          "ranking_policy_id": string
          "historical_only_disclaimer_id": string
        }
    "HistoricalPrefixMultiImportCensusStatus": "COMPLETE" | "PARTIAL_NOT_READY" | "ALL_NOT_READY"
    "HistoricalPrefixMultiImportCensusSummary": "ALL_AVAILABLE_HIGHER" | "ALL_AVAILABLE_EQUAL" | "ALL_AVAILABLE_LOWER" | "MIXED_AVAILABLE" | "PARTIAL_AVAILABILITY" | "NO_AVAILABLE_EFFECT"
    "HistoricalPrefixMultiImportCohortCensusRowView": {
          "cohort_index": number
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "confirmation_diagnostics": Array<components['schemas']["HistoricalPrefixMultiImportConfirmationDiagnosticView"]>
          "higher_count": number
          "equal_count": number
          "lower_count": number
          "unavailable_count": number
          "summary": components['schemas']["HistoricalPrefixMultiImportCensusSummary"]
        }
    "HistoricalPrefixMultiImportConcordanceCensusResponse": {
          "imports": Array<components['schemas']["HistoricalPrefixMultiImportSourceView"]>
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "census_status": components['schemas']["HistoricalPrefixMultiImportCensusStatus"]
          "pair_count": number
          "pairs": Array<components['schemas']["HistoricalPrefixMultiImportPairView"]>
          "cohort_census_count": number
          "cohort_census": Array<components['schemas']["HistoricalPrefixMultiImportCohortCensusRowView"]>
        }
    "HistoricalPrefixMultiImportConfirmationDiagnosticView": {
          "import_index": number
          "import_identity_sha256": string
          "diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
        }
    "HistoricalPrefixMultiImportPairView": {
          "left_import_index": number
          "right_import_index": number
          "metadata": components['schemas']["HistoricalPrefixCrossImportMetadataView"]
          "pair_status": components['schemas']["HistoricalPrefixCrossImportPairStatus"]
          "left_holdout_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
          "right_holdout_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
          "confirmation_target_overlap": components['schemas']["HistoricalPrefixConfirmationTargetOverlapView"] | null
        }
    "HistoricalPrefixMultiImportSourceView": {
          "import_index": number
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "holdout_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
        }
    "HistoricalPrefixOutcomeCountsView": {
          "observation_count": number
          "success_count": number
          "failure_count": number
        }
    "HistoricalPrefixRankingCandidateView": {
          "rank": number
          "identity": components['schemas']["HistoricalPrefixStrategyIdentityView"]
          "summary": components['schemas']["HistoricalPrefixStrategySummaryView"]
          "tie_break_provenance": Array<string>
        }
    "HistoricalPrefixRankingGroupView": {
          "prefix_count": number
          "status": string
          "total_candidate_count": number
          "requested_top_k": number
          "candidates": Array<components['schemas']["HistoricalPrefixRankingCandidateView"]>
        }
    "HistoricalPrefixRankingsResponse": {
          "metadata": components['schemas']["HistoricalPrefixMetadataView"]
          "top_k": number
          "groups": Array<components['schemas']["HistoricalPrefixRankingGroupView"]>
        }
    "HistoricalPrefixRateRelation": "HIGHER" | "EQUAL" | "LOWER" | "UNAVAILABLE"
    "HistoricalPrefixRecentStabilityAuditCohortComparisonView": {
          "cohort_index": number
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "reference_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "recent_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "effect_change": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relationship": components['schemas']["HistoricalPrefixTemporalHoldoutRelationship"]
        }
    "HistoricalPrefixRecentStabilityAuditResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "split": components['schemas']["HistoricalPrefixRecentStabilityAuditSplitView"]
          "audit_status": components['schemas']["HistoricalPrefixRecentStabilityAuditStatus"]
          "family_size": number
          "reference": components['schemas']["HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse"] | null
          "recent": components['schemas']["HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse"] | null
          "comparisons": Array<components['schemas']["HistoricalPrefixRecentStabilityAuditCohortComparisonView"]>
        }
    "HistoricalPrefixRecentStabilityAuditSplitView": {
          "source_temporal_split_method": string
          "audit_split_method": string
          "total_assignment_count": number
          "warmup_count": number
          "discovery_count": number
          "confirmation_count": number
          "reference_count": 0 | 250
          "recent_count": 0 | 50
          "discovery_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "discovery_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "confirmation_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "confirmation_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "reference_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "reference_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "recent_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "recent_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
        }
    "HistoricalPrefixRecentStabilityAuditStatus": "COMPLETE" | "NOT_READY_INSUFFICIENT_HISTORY"
    "HistoricalPrefixReplayPageResponse": {
          "metadata": components['schemas']["HistoricalPrefixMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixStrategyIdentityView"]
          "prefix_count": number
          "items": Array<components['schemas']["HistoricalPerDrawPrefixMetricsView"]>
          "total_count": number
          "limit": number
          "offset": number
        }
    "HistoricalPrefixSignedRateDeltaView": {
          "numerator": number
          "denominator": number
          "available": boolean
        }
    "HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "baseline": components['schemas']["HistoricalPrefixWalkForwardBaselineView"]
          "family_size": number
          "raw_test_method": string
          "adjustment_method": string
          "diagnostics": Array<components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]>
        }
    "HistoricalPrefixStrategyFeatureCohortResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "baseline": components['schemas']["HistoricalPrefixWalkForwardBaselineView"]
          "cohort_count": number
          "cohorts": Array<components['schemas']["HistoricalPrefixFeatureCohortView"]>
        }
    "HistoricalPrefixStrategyIdentityView": {
          "strategy_id": string
          "effective_strategy_id": string
          "strategy_version": string
          "replicate": number
          "identity_kind": string
          "governance_status": string
          "alias_of_strategy_id": string | null
          "equivalence_group": string | null
          "nested_prefix_supported": boolean
        }
    "HistoricalPrefixStrategyOverviewResponse": {
          "metadata": components['schemas']["HistoricalPrefixMetadataView"]
          "prefix_count": number
          "summaries": Array<components['schemas']["HistoricalPrefixStrategySummaryView"]>
          "total_count": number
        }
    "HistoricalPrefixStrategySuccessMatrixCellView": {
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "selection": components['schemas']["HistoricalPrefixSuccessSelectionIdentityView"]
          "status": string
          "source_observation_count": number
          "windows": Array<components['schemas']["HistoricalPrefixSuccessWindowSummaryView"]>
          "comparisons": Array<components['schemas']["HistoricalPrefixWindowRateComparisonView"]>
        }
    "HistoricalPrefixStrategySuccessMatrixResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "source_observation_count": number
          "prefix_counts": Array<number>
          "criteria": Array<components['schemas']["HistoricalPrefixSuccessCriterionView"]>
          "cell_count": number
          "cells": Array<components['schemas']["HistoricalPrefixStrategySuccessMatrixCellView"]>
        }
    "HistoricalPrefixStrategySuccessWindowPageResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "total_count": number
          "limit": number
          "offset": number
          "items": Array<components['schemas']["HistoricalPrefixStrategySuccessWindowResponse"]>
        }
    "HistoricalPrefixStrategySuccessWindowResponse": {
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "selection": components['schemas']["HistoricalPrefixSuccessSelectionIdentityView"]
          "status": string
          "source_observation_count": number
          "windows": Array<components['schemas']["HistoricalPrefixSuccessWindowSummaryView"]>
        }
    "HistoricalPrefixStrategySummaryView": {
          "identity": components['schemas']["HistoricalPrefixStrategyIdentityView"]
          "prefix_count": number
          "status": string
          "distinct_draw_count": number
          "replay_ticket_count": number
          "portfolio_success_count": number
          "portfolio_success_rate": components['schemas']["ExactRatioView"]
          "sum_best_main_hit_count": number
          "average_best_main_hit_count": components['schemas']["ExactRatioView"]
          "sum_total_main_hit_count": number
          "average_total_main_hit_count": components['schemas']["ExactRatioView"]
          "max_single_main_hit_count": number
          "max_portfolio_total_main_hit_count": number
          "max_hit_target": components['schemas']["HistoricalPrefixDrawIdentityView"] | null
          "m3plus_draw_count": number
          "m4plus_draw_count": number
          "m5plus_draw_count": number
          "m6_draw_count": number
          "special_hit_draw_count": number
          "special_hit_ticket_count": number
          "winning_draw_count": number
          "winning_ticket_count": number
          "no_prize_ticket_count": number
          "first_prize_ticket_count": number
          "second_prize_ticket_count": number
          "third_prize_ticket_count": number
          "fourth_prize_ticket_count": number
          "fifth_prize_ticket_count": number
          "sixth_prize_ticket_count": number
          "seventh_prize_ticket_count": number
          "general_prize_ticket_count": number
          "ranking_eligible": boolean
          "ranking_exclusion_reason": string | null
        }
    "HistoricalPrefixSuccessCriterion": "M3_PLUS" | "M4_PLUS" | "M5_PLUS" | "M6" | "M2_PLUS_SPECIAL" | "M3_PLUS_SPECIAL" | "M4_PLUS_SPECIAL" | "M5_PLUS_SPECIAL"
    "HistoricalPrefixSuccessCriterionView": {
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
          "minimum_main_hits": number
          "require_special_hit": boolean
          "measurement_mode": components['schemas']["MeasurementMode"]
        }
    "HistoricalPrefixSuccessDrawIdentityView": {
          "draw_number": number
          "draw_date": string
          "draw_sha256": string
        }
    "HistoricalPrefixSuccessPrefixCount": 1 | 2 | 3 | 4 | 5 | 10 | 15 | 20
    "HistoricalPrefixSuccessSelectionIdentityView": {
          "lottery": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
          "replicate": number
          "ticket_count": number
          "max_bet_index": number
        }
    "HistoricalPrefixSuccessSourceMetadataView": {
          "run_id": string
          "contract_version": string
          "import_identity_sha256": string
          "source_kind": string
          "source_repository": string
          "source_commit_oid": string
          "source_artifact_sha256": string
          "dataset_identity": string
          "dataset_sha256": string
          "lottery_type": string
        }
    "HistoricalPrefixSuccessStrategyIdentityView": {
          "strategy_id": string
          "effective_strategy_id": string
          "strategy_version": string
          "replicate": number
          "identity_kind": string
          "governance_status": string
          "alias_of_strategy_id": string | null
          "equivalence_group": string | null
          "nested_prefix_supported": boolean
          "descriptor_sha256": string
        }
    "HistoricalPrefixSuccessWindowSummaryView": {
          "window_kind": components['schemas']["WindowKind"]
          "window_role": components['schemas']["WindowRole"]
          "requested_draw_count": number | null
          "source_draw_count": number
          "eligible_draw_count": number
          "excluded_draw_count": number
          "success_count": number
          "failure_count": number
          "success_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"]
          "last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"]
          "first_cutoff": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"]
          "last_cutoff": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"]
          "nested_windows_independent": boolean
          "evaluation_status": components['schemas']["WindowEvaluationStatus"]
          "evidence_status": components['schemas']["EvidenceStatus"]
        }
    "HistoricalPrefixTemporalHoldoutCohortComparisonView": {
          "cohort_index": number
          "feature_key": components['schemas']["HistoricalPrefixFeatureRelationTripleView"]
          "discovery_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "confirmation_diagnostic": components['schemas']["HistoricalPrefixFeatureCohortDiagnosticView"]
          "effect_change": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relationship": components['schemas']["HistoricalPrefixTemporalHoldoutRelationship"]
        }
    "HistoricalPrefixTemporalHoldoutRelationship": "SAME_HIGHER" | "SAME_EQUAL" | "SAME_LOWER" | "DIFFERENT" | "UNAVAILABLE"
    "HistoricalPrefixTemporalHoldoutResponse": {
          "metadata": components['schemas']["HistoricalPrefixSuccessSourceMetadataView"]
          "strategy": components['schemas']["HistoricalPrefixSuccessStrategyIdentityView"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterionView"]
          "prefix_count": number
          "split": components['schemas']["HistoricalPrefixTemporalHoldoutSplitView"]
          "evaluation_status": components['schemas']["HistoricalPrefixTemporalHoldoutStatus"]
          "family_size": number
          "discovery": components['schemas']["HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse"] | null
          "confirmation": components['schemas']["HistoricalPrefixStrategyFeatureCohortDiagnosticsResponse"] | null
          "comparisons": Array<components['schemas']["HistoricalPrefixTemporalHoldoutCohortComparisonView"]>
        }
    "HistoricalPrefixTemporalHoldoutSplitView": {
          "split_method": string
          "total_assignment_count": number
          "warmup_count": number
          "discovery_count": number
          "confirmation_count": number
          "discovery_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "discovery_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "confirmation_first_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
          "confirmation_last_target": components['schemas']["HistoricalPrefixSuccessDrawIdentityView"] | null
        }
    "HistoricalPrefixTemporalHoldoutStatus": "COMPLETE" | "NOT_READY_INSUFFICIENT_HISTORY"
    "HistoricalPrefixWalkForwardBaselineView": {
          "observation_count": number
          "success_count": number
          "failure_count": number
          "success_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
        }
    "HistoricalPrefixWindowRateComparisonKind": "FULL_HISTORY_TO_LONG" | "LONG_TO_MEDIUM" | "MEDIUM_TO_SHORT" | "LONG_TO_SHORT"
    "HistoricalPrefixWindowRateComparisonView": {
          "comparison_kind": components['schemas']["HistoricalPrefixWindowRateComparisonKind"]
          "from_window_kind": components['schemas']["WindowKind"]
          "to_window_kind": components['schemas']["WindowKind"]
          "from_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "to_rate": components['schemas']["HistoricalPrefixExactSuccessRateView"]
          "delta": components['schemas']["HistoricalPrefixSignedRateDeltaView"]
          "relation": components['schemas']["HistoricalPrefixRateRelation"]
        }
    "HistoricalReplayPageResponse": {
          "run_id": string
          "strategy_id": string
          "ticket_count": number
          "items": Array<components['schemas']["HistoricalPortfolioView"]>
          "total_count": number
          "limit": number
          "offset": number
        }
    "HistoricalRunPageResponse": {
          "items": Array<components['schemas']["HistoricalRunView"]>
          "total_count": number
          "limit": number
          "offset": number
        }
    "HistoricalRunView": {
          "run_id": string
          "import_identity_sha256": string
          "manifest_sha256": string
          "contract_version": string
          "source_kind": string
          "source_repository": string
          "source_commit_oid": string
          "source_artifact_sha256": string
          "dataset_identity": string
          "dataset_sha256": string
          "legacy_run_id": string | null
          "lottery_type": string
          "started_at": string
          "completed_at": string
          "status": string
          "strategy_count": number
          "draw_count": number
          "portfolio_count": number
          "is_idempotent_replay": boolean
        }
    "HistoricalStrategySummaryListResponse": {
          "run_id": string
          "ticket_count": number
          "items": Array<components['schemas']["HistoricalStrategySummaryView"]>
        }
    "HistoricalStrategySummaryView": {
          "strategy_snapshot_id": string
          "strategy_id": string
          "effective_strategy_id": string
          "strategy_version": string
          "replicate": number
          "identity_kind": string
          "governance_status": string
          "alias_of_strategy_id": string | null
          "equivalence_group": string | null
          "nested_prefix_supported": boolean
          "ticket_count": number
          "evaluated_draws": number
          "complete_portfolios": number
          "m4plus_hit_count": number
        }
    "HistoricalSuccessQualificationCensusStatus": "COMPLETE" | "PARTIAL_NOT_READY" | "ALL_NOT_READY"
    "HistoricalSuccessQualificationEvidenceStatus": "COMPLETE" | "NOT_READY"
    "HistoricalSuccessQualificationIdentityView": {
          "strategy_id": string
          "strategy_version": string
          "replicate": number
          "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
        }
    "HistoricalSuccessQualificationImportEvidenceView": {
          "import_index": number
          "import_identity_sha256": string
          "dataset_sha256": string
          "source_artifact_sha256": string
          "source_observation_count": number
          "strategy_window_status": components['schemas']["HistoricalSuccessQualificationEvidenceStatus"]
          "temporal_holdout_status": components['schemas']["HistoricalSuccessQualificationEvidenceStatus"]
          "recent_audit_status": components['schemas']["HistoricalSuccessQualificationEvidenceStatus"]
          "recent_relationship_difference_count": number
        }
    "HistoricalSuccessQualificationInformationalFlag": "CROSS_IMPORT_UNRESOLVED" | "HISTORICAL_CONCORDANCE_OBSERVED" | "RECENT_RELATIONSHIP_DIFFERENCE"
    "HistoricalSuccessQualificationOverlapRelation": "DISJOINT" | "PARTIAL_OVERLAP" | "IDENTICAL"
    "HistoricalSuccessQualificationPairEvidenceView": {
          "left_import_index": number
          "right_import_index": number
          "pair_status": components['schemas']["HistoricalSuccessQualificationPairStatus"]
          "same_dataset_sha256": boolean
          "same_source_artifact_sha256": boolean
          "confirmation_overlap_relation": components['schemas']["HistoricalSuccessQualificationOverlapRelation"] | null
          "r1_comparable": boolean
        }
    "HistoricalSuccessQualificationPairStatus": "COMPLETE" | "LEFT_NOT_READY" | "RIGHT_NOT_READY" | "BOTH_NOT_READY"
    "HistoricalSuccessQualificationPrimaryStatus": "NOT_READY" | "EVIDENCE_INCOMPLETE" | "RESEARCH_CANDIDATE"
    "HistoricalSuccessQualificationRandomAvailabilityStatus": "COMPLETE" | "PARTIAL" | "ALL_NOT_READY"
    "HistoricalSuccessQualificationRandomBaselineAvailabilityView": {
          "availability_status": components['schemas']["HistoricalSuccessQualificationRandomAvailabilityStatus"]
          "evaluated_cell_count": number
          "ready_cell_count": number
          "raw_upper_tail_probability_count": number
          "multiple_testing_warning": string
        }
    "HistoricalSuccessQualificationRandomBaselineCellView": {
          "import_index": number
          "window_index": number
          "qualification_random_role": components['schemas']["HistoricalSuccessQualificationRandomRole"]
          "baseline": components['schemas']["HistoricalSuccessRandomBaselineResponse"]
        }
    "HistoricalSuccessQualificationRandomBaselineEvidenceResponse": {
          "qualification_identity": components['schemas']["HistoricalSuccessQualificationIdentityView"]
          "ordered_import_identity_sha256s": Array<string>
          "availability_summary": components['schemas']["HistoricalSuccessQualificationRandomBaselineAvailabilityView"]
          "ordered_cells": Array<components['schemas']["HistoricalSuccessQualificationRandomBaselineCellView"]>
        }
    "HistoricalSuccessQualificationRandomRole": "REFERENCE_ONLY" | "PRIMARY_DESCRIPTIVE_COMPARISON" | "CONFIRMATION_DESCRIPTIVE_COMPARISON" | "AUDIT_ONLY_NON_BLOCKING"
    "HistoricalSuccessRandomBaselineCellView": {
          "policy_version": string
          "import_identity_sha256": string
          "dataset_sha256": string
          "source_artifact_sha256": string
          "strategy_id": string
          "strategy_version": string
          "replicate": number
          "window_kind": components['schemas']["WindowKind"]
          "window_policy_version": string
          "prefix_count": components['schemas']["HistoricalPrefixSuccessPrefixCount"]
          "criterion": components['schemas']["HistoricalPrefixSuccessCriterion"]
        }
    "HistoricalSuccessRandomBaselineExactRationalView": {
          "numerator": string
          "denominator": string
          "decimal_18": string
        }
    "HistoricalSuccessRandomBaselineNotReadyReason": "NO_OBSERVATIONS" | "WINDOW_INCOMPLETE" | "EXCLUDED_OBSERVATIONS" | "SOURCE_TICKET_SEMANTICS_CONFLICT" | "EXACT_COMPUTATION_UNAVAILABLE"
    "HistoricalSuccessRandomBaselineReadiness": "READY" | "NOT_READY"
    "HistoricalSuccessRandomBaselineResponse": {
          "cell": components['schemas']["HistoricalSuccessRandomBaselineCellView"]
          "readiness": components['schemas']["HistoricalSuccessRandomBaselineReadiness"]
          "reason_codes": Array<components['schemas']["HistoricalSuccessRandomBaselineNotReadyReason"]>
          "sampling_policy": components['schemas']["HistoricalSuccessRandomBaselineSamplingPolicy"]
          "ticket_count_interpretation": string
          "legal_ticket_count": string
          "success_ticket_count": string
          "portfolio_success_probability": components['schemas']["HistoricalSuccessRandomBaselineExactRationalView"]
          "eligible_observation_count": number
          "excluded_observation_count": number
          "observed_success_count": number | null
          "expected_successes": components['schemas']["HistoricalSuccessRandomBaselineExactRationalView"] | null
          "upper_tail_probability": components['schemas']["HistoricalSuccessRandomBaselineExactRationalView"] | null
          "observed_ticket_position_count": number
          "observed_distinct_ticket_count": number
          "observed_duplicate_ticket_count": number
          "observation_count_with_duplicates": number
          "interpretation_caveat": string
        }
    "HistoricalSuccessRandomBaselineSamplingPolicy": "UNIFORM_IID_LEGAL_TICKETS_WITH_REPLACEMENT"
    "HistoricalSuccessResearchQualificationResponse": {
          "identity": components['schemas']["HistoricalSuccessQualificationIdentityView"]
          "ordered_import_evidence": Array<components['schemas']["HistoricalSuccessQualificationImportEvidenceView"]>
          "primary_status": components['schemas']["HistoricalSuccessQualificationPrimaryStatus"]
          "informational_flags": Array<components['schemas']["HistoricalSuccessQualificationInformationalFlag"]>
          "random_baseline_caveat": string | null
          "comparable_import_count": number
          "expected_pair_count": number
          "actual_pair_count": number
          "census_status": components['schemas']["HistoricalSuccessQualificationCensusStatus"]
          "cohort_census_count": number
          "pair_evidence": Array<components['schemas']["HistoricalSuccessQualificationPairEvidenceView"]>
        }
    "HistoricalTicketView": {
          "portfolio_position": number
          "main_numbers": Array<number>
          "special_numbers": Array<number>
          "main_hit_count": number
          "special_hit": boolean
          "ticket_sha256": string
          "legacy_row_id": string | null
          "legacy_storage_bet_index": number | null
        }
    "ImportCommitResultView": {
          "run_id": string | null
          "status": components['schemas']["IngestionRunStatus"]
          "lottery_type": components['schemas']["LotteryType"] | null
          "total_count": number
          "inserted_count": number
          "skipped_count": number
          "conflict_count": number
          "failed_count": number
          "first_draw_number": string | null
          "last_draw_number": string | null
          "completed_at": string
        }
    "ImportFileStatus": "ACCEPTED" | "IMPORTED" | "PARTIAL" | "PARTIAL_SUCCESS" | "DUPLICATE" | "CONFLICTED" | "EXCLUDED" | "INVALID" | "FAILED"
    "IngestionItemDisposition": "INSERTED" | "SKIPPED_DUPLICATE" | "SKIPPED_COMPLETED" | "CONFLICT" | "FAILED"
    "IngestionItemView": {
          "source_row_number": number
          "lottery_type": components['schemas']["LotteryType"] | null
          "draw_number": string | null
          "source": string | null
          "disposition": components['schemas']["IngestionItemDisposition"]
          "normalized_record_hash": string | null
          "message": string | null
        }
    "IngestionOperationType": "DRAW_CSV_IMPORT" | "MANUAL_SYNC" | "MISSING_DRAW_SCAN" | "BOUNDED_BACKFILL" | "SCHEDULED_SYNC" | "OFFICIAL_SCHEDULE_SYNC" | "MANUAL_FUTURE_IDENTITY_SUPPLEMENT" | "MANUAL_SCHEDULE_CERTIFICATE"
    "IngestionRunDetailResponse": {
          "run": components['schemas']["IngestionRunView"]
          "items": Array<components['schemas']["IngestionItemView"]>
          "item_count": number
          "items_truncated": boolean
        }
    "IngestionRunPageResponse": {
          "records": Array<components['schemas']["IngestionRunView"]>
          "page": number
          "page_size": number
          "total_count": number
          "total_pages": number
          "sort": Array<string>
        }
    "IngestionRunStatus": "RUNNING" | "SUCCESS" | "FAILED"
    "IngestionRunView": {
          "run_id": string
          "operation_type": components['schemas']["IngestionOperationType"]
          "status": components['schemas']["IngestionRunStatus"]
          "lottery_type": components['schemas']["LotteryType"] | null
          "source_filename": string
          "source_sha256": string
          "parser_version": string
          "trigger": components['schemas']["IngestionOperationType"]
          "provider": string | null
          "provider_version": string | null
          "requested_start": string | null
          "requested_end": string | null
          "resolved_start": string | null
          "resolved_end": string | null
          "fetched_count": number
          "total_count": number
          "inserted_count": number
          "skipped_count": number
          "conflict_count": number
          "failed_count": number
          "first_draw_number": string | null
          "last_draw_number": string | null
          "started_at": string
          "completed_at": string | null
          "error_summary": string | null
        }
    "K3ComparisonResponse": {
          "run_id": string
          "strategy": string
          "target_count": number
          "paired_count": number
          "unmatched_count": number
          "old_wins": number
          "new_wins": number
          "old_only": number
          "new_only": number
          "fair_delta": number | null
          "observed_minus_fair": number | null
          "rows": Array<components['schemas']["K3ComparisonRowView"]>
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "K3ComparisonRowView": {
          "target_draw_number": string
          "target_draw_date": string
          "match_status": string
          "source_segment": string | null
          "original_source_run_id": string | null
          "old_cell_identity": string | null
          "old": components['schemas']["ReplayBackfillPredictionItemView"] | null
          "new": components['schemas']["ReplayBackfillPredictionItemView"]
        }
    "LayoutCeilingKind": "PROVEN_OPTIMUM" | "UPPER_BOUND"
    "LayoutDecisionRowView": {
          "ticket_count": number
          "random_probability": string
          "random_value": number
          "best_known_probability": string
          "best_known_value": number
          "best_known_source": string
          "structural_gain_value": number
          "ceiling_probability": string | null
          "ceiling_value": number | null
          "ceiling_kind": components['schemas']["LayoutCeilingKind"] | null
          "gap_value": number | null
          "tickets": Array<components['schemas']["LayoutDecisionTicketView"]>
        }
    "LayoutDecisionTableResponse": {
          "lottery": components['schemas']["LayoutLottery"]
          "win_definition": string
          "rows": Array<components['schemas']["LayoutDecisionRowView"]>
        }
    "LayoutDecisionTicketView": {
          "main_numbers": Array<number>
          "special_number": number | null
        }
    "LayoutLottery": "BIG_LOTTO" | "DAILY_539" | "POWER_LOTTO"
    "LayoutWinProbabilityResponse": {
          "lottery": components['schemas']["LayoutLottery"]
          "ticket_count": number
          "win_definition": string
          "best_known_probability": string | null
          "best_known_value": number | null
          "best_known_source": string | null
          "ceiling_probability": string | null
          "ceiling_value": number | null
          "ceiling_kind": components['schemas']["LayoutCeilingKind"] | null
          "gap_value": number | null
        }
    "LifecycleStatus": "IDEA" | "OBSERVATION" | "ONLINE" | "REJECTED" | "RETIRED"
    "LiveZoneSplitRequest": {
          "num_bets": number
        }
    "LiveZoneSplitResponse": {
          "status": components['schemas']["GenerateLiveZoneSplitBetsStatus"]
          "bets": Array<Array<number>> | null
          "coverage_rate": number | null
          "total_unique_numbers": number | null
          "method": string | null
          "philosophy": string | null
          "reason_code": components['schemas']["GenerateLiveZoneSplitBetsReason"] | null
        }
    "LotteryType": "DAILY_539" | "BIG_LOTTO" | "POWER_LOTTO"
    "MeasurementMode": "CANDIDATE_COVERAGE" | "LEGAL_TICKET_PRIZE" | "OFFICIAL_PRIZE_TIER"
    "MultiWindowRowView": {
          "lottery_type": string
          "run_id": string
          "strategy_id": string
          "strategy_version": string
          "native_ticket_count": number
          "window_kind": string
          "window_role": string
          "status": string
          "source_target_count": number
          "requested_target_count": number | null
          "actual_target_count": number
          "first_target_id": string | null
          "first_target_date": string | null
          "last_target_id": string | null
          "last_target_date": string | null
          "observed_winning_target_count": number
          "observed_winning_target_rate": components['schemas']["ExactRationalView"] | null
          "observed_ticket_count": number
          "observed_winning_ticket_count": number
          "observed_ticket_winning_rate": components['schemas']["ExactRationalView"] | null
          "prize_tier_vector": Array<components['schemas']["TierCountView"]>
          "highest_prize_tier": string | null
          "null_single_ticket_probability": components['schemas']["ExactRationalView"]
          "null_portfolio_probability": components['schemas']["ExactRationalView"]
          "expected_null_target_successes": components['schemas']["ExactRationalView"] | null
          "observed_minus_null_rate": components['schemas']["ExactRationalView"] | null
          "lift_vs_null": components['schemas']["ExactRationalView"] | null
          "raw_p_value": components['schemas']["ExactRationalView"] | null
          "by_adjusted_p_value": components['schemas']["ExactRationalView"] | null
          "observed_winning_target_rate_exact_ref"?: number | null
          "observed_ticket_winning_rate_exact_ref"?: number | null
          "null_single_ticket_probability_exact_ref"?: number | null
          "null_portfolio_probability_exact_ref"?: number | null
          "by_adjusted_p_value_exact_ref"?: number | null
          "evidence_status": string
        }
    "MultiWindowSuccessWindowsResponse": {
          "lottery_type": string
          "run_id": string
          "schema_version": string
          "source_sha256": string
          "source_commit": string
          "strategy_set_fingerprint": string
          "status": string
          "draw_count": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
          "event": string
          "evidence_status": string
          "research_only": boolean
          "promotion_allowed": boolean
          "window_definitions": Array<components['schemas']["WindowDefinitionView"]>
          "null_contract": components['schemas']["NullContractView"]
          "strategy_count": number
          "family_size": number
          "rows": Array<components['schemas']["MultiWindowRowView"]>
          "stability": Array<components['schemas']["StabilityDeltaView"]>
          "displayed_exact_rational_binary"?: Array<Array<unknown>> | null
          "source_authority": string
        }
    "NormalizedDrawPreviewView": {
          "source_row_number": number
          "lottery_type": components['schemas']["LotteryType"]
          "draw_number": string
          "draw_date": string
          "main_numbers": Array<number>
          "special_numbers": Array<number>
          "source_reference": string | null
          "normalized_record_hash": string
        }
    "NullContractView": {
          "lottery_type": string
          "game_spec": string
          "sampling_policy": string
          "official_evaluator": string
          "prize_rule_version": string
          "prize_rule_source_sha256": string
          "legal_ticket_count": number
          "any_prize_ticket_count": number
          "single_ticket_any_prize_probability": components['schemas']["ExactRationalView"]
          "portfolio_formula": string
          "hit_state_weights": Array<Record<string, unknown>>
        }
    "OfficialRankingBestTested": {
          "strategy_id": string
          "strategy_name": string
          "ticket_count": number | null
          "predictive_gain": number | null
          "p_value": number
          "p_holm": number
        }
    "OfficialRankingEligibilitySummary": {
          "strategy_versions": number
          "included": number
          "excluded": number
          "excluded_by_reason": components['schemas']["OfficialRankingExclusionCounts"]
        }
    "OfficialRankingExclusionCounts": {
          "NO_MANIFEST": number
          "CUTOFF_UNKNOWN": number
          "SOURCE_UNKNOWN": number
          "CONFIRMED_FUTURE_PARAMETERS"?: number
        }
    "OfficialRankingFamilyVerdict": {
          "verdict": "PREDICTION_SIGNIFICANT" | "LAYOUT_ONLY" | "NO_EDGE" | "NOT_ENOUGH_DATA"
          "alpha": number
          "ranked": number
          "layout_above_random": number
          "tested": number
          "holm_significant": number
          "bh_significant": number
          "best": components['schemas']["OfficialRankingBestTested"] | null
        }
    "OfficialRankingParameterSourceSummary": {
          "items_total": number
          "counts_by_category": Record<string, number>
          "counts_by_lookahead_status": Record<string, number>
          "registry_status": "READY" | "FALLBACK"
          "failure_reason": string | null
        }
    "OfficialRankingResponse": {
          "lottery_type": components['schemas']["LotteryType"]
          "window": "FULL" | "RECENT_750" | "RECENT_300" | "RECENT_50"
          "baseline_policy": string
          "items": Array<components['schemas']["OfficialRankingRow"]>
          "eligibility_summary": components['schemas']["OfficialRankingEligibilitySummary"]
          "parameter_source_summary": components['schemas']["OfficialRankingParameterSourceSummary"]
          "excluded_items"?: Array<components['schemas']["OfficialRankingRow"]> | null
          "run_diagnostics"?: Array<components['schemas']["OfficialRankingRunDiagnostic"]>
          "family_verdict"?: components['schemas']["OfficialRankingFamilyVerdict"] | null
        }
    "OfficialRankingRow": {
          "strategy_id": string
          "strategy_name": string
          "registered": boolean
          "strategy_version": string
          "source_parity": components['schemas']["OfficialRankingSourceParity"]
          "parameter_source_category": "RULES_OR_MATH" | "BACKTEST_SELECTED" | "PORTED_ONLY" | "SOURCE_UNKNOWN" | "PENDING_AUDIT"
          "parameter_lookahead_status": "CONFIRMED_NO_FUTURE" | "CONFIRMED_FUTURE" | "UNDETERMINED" | "NOT_AUDITED"
          "parameter_source_text": string
          "parameter_source_reason": string | null
          "parameter_source_group_id": string | null
          "execution_version": string
          "dataset_identity": string
          "run_id": string
          "scope_status": "MANIFEST" | "OUTSIDE_MANIFEST" | "UNLINKED" | "WINDOW_UNDETERMINED"
          "missing_target_evidence": number
          "conflicting_target_evidence": number
          "ticket_count": number | null
          "target_ids": Array<string>
          "start_date": string | null
          "end_date": string | null
          "successes": number
          "evaluated": number
          "missing": number
          "unknown": number
          "failed_count"?: number
          "not_eligible_count"?: number
          "warmup_excluded_count"?: number
          "rate": number | null
          "baseline": number | null
          "delta": number | null
          "exact_expectation": number | null
          "structural_gain": number | null
          "predictive_gain": number | null
          "structural_parent_id"?: string | null
          "structural_variant_id"?: string | null
          "original_rate"?: number | null
          "original_evaluated"?: number | null
          "predictive_gain_ci_low"?: number | null
          "predictive_gain_ci_high"?: number | null
          "predictive_gain_p_value"?: number | null
          "predictive_gain_p_holm"?: number | null
          "predictive_gain_shrunk"?: number | null
          "minimum_detectable_gain"?: number | null
          "merged_into"?: string | null
          "zero_predictive_gain"?: boolean
          "unknown_reason": string | null
          "rank": number | null
          "comparison_rank"?: number | null
          "comparison_group_id"?: string | null
          "comparison_group_size"?: number | null
          "ticket_sequence_fingerprint"?: string | null
          "same_tickets_as"?: string | null
          "represented_by_run_id"?: string | null
          "run_outcome_conflict"?: boolean
          "comparison_p_holm"?: number | null
          "comparison_note"?: "NOT_RANKED" | "SINGLE_ROW_GROUP" | "DUPLICATE_STRATEGY" | "DRAW_EVIDENCE_MISMATCH" | "DRAW_EVIDENCE_UNVERIFIED" | "TICKET_EVIDENCE_UNVERIFIED" | null
          "ranking_exclusion_reason"?: "NO_MANIFEST" | "CUTOFF_UNKNOWN" | "SOURCE_UNKNOWN" | "CONFIRMED_FUTURE_PARAMETERS" | null
        }
    "OfficialRankingRunDiagnostic": {
          "kind": string
          "run_id": string
          "matrix_reason": string
          "successes"?: number
          "evaluated"?: number
          "denominator"?: number
          "rate"?: null
          "baseline"?: null
          "delta"?: null
          "rank"?: null
        }
    "OfficialRankingSourceParity": {
          "conclusion": "SAME" | "TIE_ONLY" | "DIFFERENT" | "UNSEEDED" | "UNRESOLVED" | "NO_ORIGINAL" | "NOT_CHECKED" | "UNAVAILABLE"
          "compared_periods": number | null
          "different_periods": number | null
          "repaired_strategy_id": string | null
          "repaired_strategy_enabled": boolean | null
        }
    "OverviewPrefixCount": 10 | 15 | 20
    "P638CurrentRankingPageResponse": {
          "run_id": string
          "strategy_set_fingerprint": string
          "items": Array<components['schemas']["P638RankingView"]>
          "disclaimer"?: string
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638DrawPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["P638DrawView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638DrawView": {
          "draw_number": string
          "draw_date": string
          "winning_zone1_numbers": Array<number>
          "winning_zone2_number": number
        }
    "P638HitDistributionView": {
          "value": number
          "count": number
        }
    "P638MetricsResponse": {
          "run_id": string
          "strategy_id": string | null
          "target_count": number
          "complete_target_count": number
          "excluded_target_count": number
          "failed_target_count": number
          "ticket_count": number
          "combined_zone1_4plus_zone2_hit_count": number
          "zone1_hit_distribution": Array<components['schemas']["P638HitDistributionView"]>
          "zone2_hit_distribution": Array<components['schemas']["P638HitDistributionView"]>
          "first_draw_number": string | null
          "first_draw_date": string | null
          "last_draw_number": string | null
          "last_draw_date": string | null
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638PrizeTierCountView": {
          "prize_tier": string
          "count": number
        }
    "P638RankingPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["P638RankingView"]>
          "disclaimer"?: string
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638RankingView": {
          "run_id": string
          "rank": number
          "strategy_id": string
          "strategy_version": string
          "native_ticket_count": number
          "eligible_target_count": number
          "winning_target_count": number
          "winning_target_rate": number
          "total_complete_ticket_count": number
          "winning_ticket_count": number
          "ticket_winning_rate": number
          "prize_tier_counts": Array<components['schemas']["P638PrizeTierCountView"]>
          "highest_prize_tier_achieved": string | null
          "first_eligible_draw": string | null
          "last_eligible_draw": string | null
          "prize_rule_version": string
          "prize_rule_provenance": string
          "provenance": string
        }
    "P638ReplayPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["P638ReplayView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638ReplayView": {
          "target_id": string
          "run_id": string
          "strategy_snapshot_id": string
          "strategy_id": string
          "strategy_version": string
          "target_draw_number": string
          "target_draw_date": string
          "history_boundary_draw_number": string | null
          "history_boundary_date": string | null
          "history_length": number
          "expected_ticket_count": number
          "status": string
          "exclusion_reason": string | null
          "failure_reason": string | null
          "actual_zone1_numbers": Array<number>
          "actual_zone2_number": number
          "source_target_locator": string | null
          "source_run_id": string | null
          "source_replay_sha256": string | null
          "provenance": string
          "reason_type": string | null
          "reason": string | null
          "target_success": boolean | null
          "tickets": Array<components['schemas']["P638TicketView"]>
        }
    "P638RunPageResponse": {
          "items": Array<components['schemas']["P638RunView"]>
          "total_count": number
          "limit": number
          "offset": number
        }
    "P638RunView": {
          "run_id": string
          "import_identity_sha256": string
          "manifest_sha256": string
          "contract_version": string
          "source_run_id": string
          "source_replay_sha256": string
          "source_draw_db_sha256": string
          "source_commit_oid": string
          "source_content_sha256": string
          "second_zone_ssot_version": string
          "status": string
          "started_at": string
          "completed_at": string
          "strategy_count": number
          "draw_count": number
          "complete_target_count": number
          "excluded_target_count": number
          "failed_target_count": number
          "ticket_count": number
          "first_draw_number": string
          "first_draw_date": string
          "last_draw_number": string
          "last_draw_date": string
          "is_idempotent_replay": boolean
        }
    "P638StrategyPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["P638StrategyView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "P638StrategyView": {
          "strategy_snapshot_id": string
          "run_id": string
          "strategy_id": string
          "display_label": string
          "strategy_version": string
          "executable": boolean
          "adapter_path": string | null
          "native_ticket_count": number | null
          "min_history": number | null
          "zone1_contract": string
          "zone2_contract": string
          "lifecycle_status": string
          "replay_status": string
          "source_run_id": string | null
          "source_replay_sha256": string | null
          "source_paths": Array<string>
          "provenance": string
          "exclusion_reason": string | null
          "complete_target_count": number
          "excluded_target_count": number
          "failed_target_count": number
          "ticket_count": number
          "zone1_hit_distribution": Array<components['schemas']["P638HitDistributionView"]>
          "zone2_hit_distribution": Array<components['schemas']["P638HitDistributionView"]>
          "first_draw_number": string | null
          "first_draw_date": string | null
          "last_draw_number": string | null
          "last_draw_date": string | null
        }
    "P638TicketView": {
          "ticket_id": string
          "ticket_position": number
          "predicted_zone1_numbers": Array<number>
          "predicted_zone2_number": number
          "actual_zone1_numbers": Array<number>
          "actual_zone2_number": number
          "zone1_hit_count": number
          "zone2_hit": boolean
          "status": string
          "source_run_id": string
          "source_replay_sha256": string
          "source_record_locator": string | null
          "second_zone_ssot_version": string
          "provenance": string
          "is_winner": boolean
          "prize_tier": string | null
          "prize_tier_order": number | null
          "prize_amount": number | null
        }
    "RankingExclusionImportRecord": {
          "strategy_id": string
          "strategy_version": string
          "lottery_type": string
          "evaluation_window": string
          "run_id": string
          "exclusion_reason": "NO_MANIFEST" | "CUTOFF_UNKNOWN" | "SOURCE_UNKNOWN" | "CONFIRMED_FUTURE_PARAMETERS"
        }
    "RankingExclusionImportRequest": {
          "items": Array<components['schemas']["RankingExclusionImportRecord"]>
          "archive_version"?: 1 | 2
        }
    "ReplayBackfillBindingSourceView": {
          "source_kind": string
          "source_locator": string
        }
    "ReplayBackfillCoverageResponse": {
          "lottery_type"?: components['schemas']["LotteryType"] | null
          "expected_strategy_count": number
          "expected_target_count": number
          "expected_cell_count": number
          "completed_cell_count": number
          "failed_cell_count": number
          "closed_cell_count": number
          "complete_coverage_percent": number
          "missing_strategy_ids": Array<string>
          "run_id": string | null
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "ReplayBackfillCoverageSummaryResponse": {
          "lottery_type": components['schemas']["LotteryType"]
          "expected_strategy_count": number
          "expected_target_count": number
          "expected_cell_count": number
          "run_id": string | null
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "ReplayBackfillErrorResponse": {
          "error_code": string
        }
    "ReplayBackfillHistoryCountsView": {
          "expected_cell_count": number
          "persisted_cell_count": number
          "saved_prediction_cell_count": number
          "saved_ticket_count": number
          "pending_cell_count": number
          "execution_status_counts": Record<string, number>
        }
    "ReplayBackfillHistoryScopeView": {
          "strategy_identity_source": string
          "persisted_history_source": string
          "run_selection_rule": string
          "runs": Record<string, components['schemas']["ReplayBackfillRunScopeView"]>
        }
    "ReplayBackfillPredictedTicketView": {
          "ticket_position": number | null
          "main_numbers": Array<number> | null
          "special_numbers": Array<number>
          "main_hit_count": number | null
          "special_hit": boolean | null
          "prize_tier": string | null
          "ticket_identity"?: components['schemas']["ReplayBackfillTicketIdentityView"] | null
        }
    "ReplayBackfillPredictionCutoffView": {
          "status": string
          "draw_number"?: string | null
          "draw_date"?: string | null
          "source_identity"?: string | null
          "source_locator"?: string | null
          "source_hash"?: string | null
          "history_draw_count"?: number | null
          "reason_code"?: string | null
        }
    "ReplayBackfillPredictionItemView": {
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
          "target_draw_number": string
          "target_draw_date": string
          "prediction_status": string
          "source_history_provenance_status": "VERIFIED" | "UNKNOWN" | "UNVERIFIED"
          "research_portfolio_qualification"?: components['schemas']["ReplayBackfillResearchPortfolioQualificationView"] | null
          "predicted_tickets": Array<components['schemas']["ReplayBackfillPredictedTicketView"]>
          "actual_main_numbers": Array<number>
          "actual_special_numbers": Array<number>
          "source_kind": string
          "data_status": string
          "training": components['schemas']["ReplayBackfillTrainingView"]
          "portfolio_any_prize": boolean | null
          "uniform_eight_reference"?: components['schemas']["ReplayUniformEightReferenceView"] | null
          "research_main_three"?: components['schemas']["ReplayMainThreeReferenceView"] | null
          "best_main_hits": number | null
          "run_id"?: string | null
          "lifecycle_status"?: string | null
          "identity_status"?: string | null
          "evaluation_status"?: string | null
          "prediction_cutoff"?: components['schemas']["ReplayBackfillPredictionCutoffView"] | null
          "source_identity"?: string | null
          "source_hash"?: string | null
          "strategy_fingerprint"?: string | null
          "dataset_identity"?: string | null
          "history_fingerprint"?: string | null
          "engine_version"?: string | null
          "execution_version"?: string | null
        }
    "ReplayBackfillPredictionPageResponse": {
          "run_id": string | null
          "total_count": number
          "items": Array<components['schemas']["ReplayBackfillPredictionItemView"]>
          "next_cursor": string | null
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "ReplayBackfillResearchPortfolioDuplicateGroupView": {
          "main_numbers": Array<number>
          "positions": Array<number>
        }
    "ReplayBackfillResearchPortfolioQualificationView": {
          "status": "PASS" | "FAIL" | "UNKNOWN"
          "reason_code": string | null
          "duplicate_groups": Array<components['schemas']["ReplayBackfillResearchPortfolioDuplicateGroupView"]>
          "import_qualification": "NOT_QUALIFIED" | "UNKNOWN"
        }
    "ReplayBackfillRunListItemView": {
          "run_id": string
          "lottery_type"?: string | null
          "created_at": string
          "execution_version"?: string | null
          "dataset_identity"?: string | null
          "source_identity"?: string | null
          "source_kind"?: string | null
          "source_locator"?: string | null
          "source_hash"?: string | null
          "source_count": number
          "main_source"?: components['schemas']["ReplayBackfillRunSourceView"] | null
          "target_draw_count"?: number | null
          "expected_cell_count": number
          "status": string
          "status_counts"?: Record<string, number> | null
        }
    "ReplayBackfillRunListResponse": {
          "items": Array<components['schemas']["ReplayBackfillRunListItemView"]>
          "total_count": number
          "next_cursor"?: string | null
        }
    "ReplayBackfillRunScopeView": {
          "run_id"?: string | null
          "created_at"?: string | null
          "dataset_identity"?: string | null
          "execution_version"?: string | null
          "source"?: components['schemas']["ReplayBackfillRunSourceView"] | null
        }
    "ReplayBackfillRunSourceView": {
          "identity_status"?: string | null
          "source_identity"?: string | null
          "source_kind"?: string | null
          "source_locator"?: string | null
          "source_hash"?: string | null
          "artifact_only"?: boolean | null
        }
    "ReplayBackfillStrategyHistoryCountsResponse": {
          "run_id": string
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
          "evaluated_target_count": number
          "persisted_cell_count": number
          "saved_ticket_count": number
          "execution_status_counts": Record<string, number>
        }
    "ReplayBackfillStrategyItemView": {
          "strategy_id": string
          "strategy_version": string | null
          "display_name": string
          "lottery_type": components['schemas']["LotteryType"]
          "lifecycle_status": string
          "data_status": string
          "source_kind": string
          "executable": boolean
          "available_target_count"?: number | null
          "earliest_target_draw_number"?: string | null
          "latest_target_draw_number"?: string | null
          "native_ticket_count"?: number | null
          "training_status": string
          "inventory_lifecycle_status"?: string | null
          "inventory_data_status"?: string | null
          "inventory_source_kind"?: string | null
          "inventory_source_locator"?: string | null
          "strategy_source_identity"?: string | null
          "reconstructable"?: boolean | null
          "wrapper_callable"?: boolean | null
          "backfill_native_binding"?: boolean | null
          "backfill_native_binding_sources"?: Array<components['schemas']["ReplayBackfillBindingSourceView"]>
          "backfill_runnable"?: boolean | null
          "execution_block_reason"?: string | null
          "history_status"?: string | null
          "history_statuses"?: Array<string>
          "history_run_id"?: string | null
          "history_scope"?: string | null
          "history_source_identity_status"?: string | null
          "history_counts"?: components['schemas']["ReplayBackfillHistoryCountsView"] | null
          "default_run_id"?: string | null
          "default_run_rule"?: string | null
        }
    "ReplayBackfillStrategyPageResponse": {
          "items": Array<components['schemas']["ReplayBackfillStrategyItemView"]>
          "total_count": number
          "history_scope"?: components['schemas']["ReplayBackfillHistoryScopeView"] | null
          "next_cursor": string | null
          "strategy_history_counts"?: components['schemas']["ReplayBackfillStrategyHistoryCountsResponse"] | null
        }
    "ReplayBackfillStrategyRunItemResponse": {
          "run_id": string
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
          "run_created_at": string
          "inventory_present": boolean
          "associated_cell_count": number
          "unique_target_draw_count": number
          "execution_identity_count": number
          "execution_status_counts": Record<string, number>
          "earliest_target_draw_date": string | null
          "latest_target_draw_date": string | null
        }
    "ReplayBackfillStrategyRunsPageResponse": {
          "total_run_version_matches": number
          "items": Array<components['schemas']["ReplayBackfillStrategyRunItemResponse"]>
          "has_more": boolean
          "limit": number
          "offset": number
        }
    "ReplayBackfillTicketIdentityView": {
          "lottery_type": components['schemas']["LotteryType"]
          "run_id": string
          "target_draw_id": string
          "strategy_id": string
          "strategy_version": string
          "ticket_position": number
        }
    "ReplayBackfillTrainingView": {
          "training_status": string
          "model_version"?: string | null
          "training_cutoff"?: string | null
          "training_artifact_id"?: string | null
          "training_cutoff_draw_id"?: string | null
          "validation_first_draw_id"?: string | null
          "validation_last_draw_id"?: string | null
          "validation_draw_count"?: number | null
        }
    "ReplayCellStatus": "NOT_ELIGIBLE" | "COMPLETE" | "TYPED_CLOSURE" | "FAILED" | "MISSING" | "PARTIAL"
    "ReplayDataStatus": "HAS_HISTORY" | "REBUILDABLE" | "REBUILDABLE" | "NO_HISTORY" | "ARTIFACT_ONLY" | "CODE_ONLY" | "REJECTED"
    "ReplayExecutionCapability": "EXECUTABLE" | "UNAVAILABLE" | "ARTIFACT_ONLY"
    "ReplayExecutionRequest": {
          "lottery_type": components['schemas']["LotteryType"]
          "dataset_id": string
          "dataset_version": string
          "targets": Array<components['schemas']["ReplayExecutionTargetRequest"]>
          "strategy_ids": Array<string>
          "maximum_history_draws"?: number | null
          "minimum_history_draws"?: number | null
        }
    "ReplayExecutionResponse": {
          "snapshots": Array<components['schemas']["ReplayExecutionSnapshotView"]>
        }
    "ReplayExecutionSnapshotView": {
          "snapshot_schema_version": string
          "dataset_id": string
          "dataset_version": string
          "lottery_type": components['schemas']["LotteryType"]
          "source_mode": components['schemas']["ReplaySourceMode"]
          "target_draw_number": string
          "target_draw_date": string
          "cutoff_draw_number"?: string | null
          "cutoff_draw_date"?: string | null
          "strategy_id": string
          "strategy_version"?: string | null
          "adapter_strategy_id"?: string | null
          "adapter_strategy_name"?: string | null
          "adapter_strategy_version"?: string | null
          "history_status": string
          "history_reason_code"?: string | null
          "causal_history_count"?: number | null
          "causal_history_sha256"?: string | null
          "prediction_status"?: string | null
          "prediction_reason_code"?: string | null
          "predicted_main_numbers"?: Array<number> | null
          "result_sha256": string
        }
    "ReplayExecutionTargetRequest": {
          "draw_number": string
          "draw_date": string
        }
    "ReplayLifecycleStatus": "ONLINE" | "OBSERVATION" | "OFFLINE" | "REJECTED" | "ARTIFACT_ONLY" | "CODE_ONLY" | "UNREGISTERED_IDENTIFIED" | "IDEA" | "RETIRED"
    "ReplayMainThreeAggregateView": {
          "strategy_version": string
          "dataset_identity": string
          "execution_version": string
          "scorer_version": string | null
          "eligible_draws": number
          "unknown_draws": number
          "successes": number
          "success_rate_percent": number | null
          "unknown_provenance_draws": number
          "baseline_success_rate_percent": number | null
          "difference_from_baseline_pp": number | null
        }
    "ReplayMainThreeReferenceView": {
          "metric_id": string
          "status": "SCORABLE" | "UNKNOWN"
          "success": boolean | null
          "scorer_version": string | null
        }
    "ReplayMainThreeSummaryView": {
          "run_id": string
          "strategy_id": string
          "metric_id": string
          "unrelated_cells": number
          "groups": Array<components['schemas']["ReplayMainThreeAggregateView"]>
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "ReplayOverallAggregateResponse": {
          "run_payload_sha256": string
          "source_snapshot_count": number
          "scored_count": number
          "history_closed_count": number
          "prediction_closed_count": number
          "target_outcome_not_found_count": number
          "target_identity_mismatch_count": number
          "first_prize_count": number
          "second_prize_count": number
          "third_prize_count": number
          "fourth_prize_count": number
          "fifth_prize_count": number
          "sixth_prize_count": number
          "seventh_prize_count": number
          "general_prize_count": number
          "no_prize_count": number
          "aggregate_sha256": string
        }
    "ReplayPortfolioRankingCandidateView": {
          "rank": number
          "ticket_count": number
          "members": Array<components['schemas']["ReplayPortfolioRankingMemberView"]>
          "target_count": number
          "total_ticket_count": number
          "scored_count": number
          "history_closed_count": number
          "prediction_closed_count": number
          "target_outcome_not_found_count": number
          "target_identity_mismatch_count": number
          "first_prize_count": number
          "second_prize_count": number
          "third_prize_count": number
          "fourth_prize_count": number
          "fifth_prize_count": number
          "sixth_prize_count": number
          "seventh_prize_count": number
          "general_prize_count": number
          "no_prize_count": number
          "winning_ticket_count": number
          "candidate_sha256": string
        }
    "ReplayPortfolioRankingGroupView": {
          "ticket_count": number
          "status": string
          "total_candidate_count": number
          "candidates": Array<components['schemas']["ReplayPortfolioRankingCandidateView"]>
        }
    "ReplayPortfolioRankingMemberView": {
          "source_position": number
          "strategy_id": string
          "strategy_version"?: string | null
        }
    "ReplayPortfolioRankingResponse": {
          "artifact_schema_version": string
          "ranking_policy_id": string
          "source_scoring_artifact_payload_sha256": string
          "source_replay_artifact_payload_sha256": string
          "dataset_id": string
          "dataset_version": string
          "lottery_type": string
          "target_count": number
          "strategy_count": number
          "top_k": number
          "groups": Array<components['schemas']["ReplayPortfolioRankingGroupView"]>
          "artifact_sha256": string
        }
    "ReplayPrefixCount": 1 | 2 | 3 | 4 | 5 | 10 | 15 | 20
    "ReplayScoredPredictionView": {
          "run_payload_sha256": string
          "ordinal": number
          "source_snapshot_result_sha256": string
          "scored_result_sha256": string
          "target_draw_number": string
          "target_draw_date": string
          "strategy_id": string
          "strategy_version"?: string | null
          "source_history_status": string
          "source_history_reason_code"?: string | null
          "source_prediction_status"?: string | null
          "source_prediction_reason_code"?: string | null
          "scoring_status": string
          "scoring_reason_code"?: string | null
          "predicted_main_numbers"?: Array<number> | null
          "target_outcome_sha256"?: string | null
          "main_number_hit_count"?: number | null
          "special_number_hit"?: boolean | null
          "prize_tier_id"?: string | null
          "prize_official_label"?: string | null
          "no_prize_result"?: string | null
        }
    "ReplayScoringRunResponse": {
          "scoring_artifact_schema_version": string
          "scoring_artifact_payload_sha256": string
          "source_replay_artifact_payload_sha256": string
          "dataset_id": string
          "dataset_version": string
          "lottery_type": string
          "target_count": number
          "strategy_count": number
          "scored_record_count": number
          "overall_aggregate_sha256": string
        }
    "ReplaySourceMode": "TARGET_NATIVE"
    "ReplayStrategyAdapterMappingView": {
          "replay_adapter": string
          "implementation_locator": string
          "strategy_id": string
          "strategy_version": string
        }
    "ReplayStrategyAggregateView": {
          "run_payload_sha256": string
          "ordinal": number
          "strategy_id": string
          "strategy_version"?: string | null
          "source_snapshot_count": number
          "scored_count": number
          "history_closed_count": number
          "prediction_closed_count": number
          "target_outcome_not_found_count": number
          "target_identity_mismatch_count": number
          "first_prize_count": number
          "second_prize_count": number
          "third_prize_count": number
          "fourth_prize_count": number
          "fifth_prize_count": number
          "sixth_prize_count": number
          "seventh_prize_count": number
          "general_prize_count": number
          "no_prize_count": number
          "aggregate_sha256": string
        }
    "ReplayStrategyBindingEvidenceView": {
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
          "source_kind": string
          "source_locator": string
        }
    "ReplayStrategyExecutableIdentityView": {
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "strategy_version": string
        }
    "ReplayStrategyIdentityMappingView": {
          "source_kind": string
          "source_locator": string
          "strategy_id": string
          "strategy_version": string | null
          "mapping_kind": string
          "source_status": string | null
        }
    "ReplayStrategyInventoryItemView": {
          "lottery_type": components['schemas']["LotteryType"]
          "strategy_id": string
          "display_name": string
          "strategy_version": string | null
          "source_kind": string
          "source_locator": string
          "lifecycle_status": components['schemas']["ReplayLifecycleStatus"]
          "replay_data_status": components['schemas']["ReplayDataStatus"]
          "execution_capability": components['schemas']["ReplayExecutionCapability"]
          "reconstructable": boolean | null
          "wrapper_callable": boolean | null
          "backfill_native_binding": boolean | null
          "backfill_runnable": boolean
          "execution_block_reason": string | null
          "reconstruction_reason": string
          "historical_data_count": number
          "native_ticket_count"?: number | null
          "historical_execution_count": number
          "alias_or_identity_mapping": Array<components['schemas']["ReplayStrategyIdentityMappingView"]>
          "adapter_mapping": components['schemas']["ReplayStrategyAdapterMappingView"] | null
          "backfill_native_binding_sources": Array<components['schemas']["ReplayStrategyBindingEvidenceView"]>
          "source_statuses": Array<string>
        }
    "ReplayStrategyInventoryResponse": {
          "total_discovered_strategies": number
          "total_unique_strategies": number
          "total_executable": number
          "total_backfill_runnable": number
          "total_reconstructable": number
          "total_has_history": number
          "total_no_history": number
          "total_artifact_only": number
          "total_code_only": number
          "total_rejected": number
          "total_unregistered_identified": number
          "unresolved_source_count": number
          "lifecycle_status_counts": Record<string, number>
          "source_status_counts": Record<string, number>
          "replay_data_status_counts": Record<string, number>
          "execution_capability_counts": Record<string, number>
          "backfill_native_binding_counts": Record<string, number>
          "source_counts": Array<components['schemas']["ReplayStrategySourceCountView"]>
          "source_integrity_issues": Array<string>
          "executable_strategy_ids": Array<components['schemas']["ReplayStrategyExecutableIdentityView"]>
          "backfill_runnable_strategy_ids": Array<components['schemas']["ReplayStrategyExecutableIdentityView"]>
          "applied_filters": Record<string, string | null>
          "strategy_count": number
          "strategies": Array<components['schemas']["ReplayStrategyInventoryItemView"]>
        }
    "ReplayStrategySourceCountView": {
          "source_kind": string
          "source_identity_count": number
          "source_row_count": number
          "evidence_file_count": number
        }
    "ReplayUniformEightAggregateView": {
          "strategy_version": string
          "ticket_count": number | null
          "scorable_draws": number
          "unknown_draws": number
          "successes": number
          "success_rate_percent": number | null
          "unknown_provenance_draws": number
          "baseline_kind": "UNIFORM_RANDOM_DISJOINT_K2" | "UNIFORM_RANDOM_DISJOINT_K3" | "UNKNOWN"
          "baseline_success_rate_percent": number | null
          "difference_from_baseline_pp": number | null
        }
    "ReplayUniformEightReferenceView": {
          "status": "SCORABLE" | "UNKNOWN"
          "ticket_count": number | null
          "any_prize": boolean | null
        }
    "ReplayUniformEightSummaryView": {
          "run_id": string | null
          "strategy_id": string
          "metric_id": string
          "groups": Array<components['schemas']["ReplayUniformEightAggregateView"]>
          "selection_end_draw_id"?: number | null
          "hidden_after_selection_count"?: number
        }
    "ReproductionStatus": "BACKTESTED" | "CLOSED_UNEXECUTABLE" | "DUPLICATE_ALIAS" | "OWNER_DECISION_REQUIRED"
    "RequestValidationIssueView": {
          "location": string
          "type": string
        }
    "SourceReferenceView": {
          "repository_path": string
          "file_sha256": string
        }
    "StabilityDeltaView": {
          "strategy_id": string
          "strategy_version": string
          "from_window": string
          "to_window": string
          "delta_observed_winning_target_rate": components['schemas']["ExactRationalView"] | null
          "relation": string
        }
    "StrategyCombinationHitRateBlock": {
          "status": string
          "value": string
          "owner": string
        }
    "StrategyEvidenceBestStrategyBlock": {
          "status": string
          "reason": string
        }
    "StrategyEvidenceItem": {
          "strategy_id": string
          "strategy_version": string
          "replicate": number | string
          "display_name": string
          "lifecycle_status": components['schemas']["LifecycleStatus"]
          "executable": boolean
          "supported_lottery_types": Array<components['schemas']["LotteryType"]>
          "minimum_history": number
          "provenance": Array<string>
          "adapter_available": boolean
          "registration_status": components['schemas']["EvidenceRegistrationStatus"]
          "definition_status": components['schemas']["DefinitionAvailabilityStatus"]
          "verification_status": components['schemas']["EvidenceVerificationStatus"]
          "unavailable_reason_code": string | null
        }
    "StrategyEvidenceResponse": {
          "items": Array<components['schemas']["StrategyEvidenceItem"]>
          "best_strategy": components['schemas']["StrategyEvidenceBestStrategyBlock"]
          "strategy_combination_hit_rate": components['schemas']["StrategyCombinationHitRateBlock"]
          "d3": components['schemas']["D3AvailabilityBlock"]
        }
    "StrategyMatrixStructuralResponse": {
          "schema_id": string
          "schema_version": string
          "projection_sha256": string
          "authority": components['schemas']["StructuralMatrixAuthorityView"]
          "scope": string
          "supported_ticket_counts": Array<number>
          "metric": components['schemas']["StructuralMatrixMetricView"]
          "claim_boundary": components['schemas']["StructuralMatrixClaimBoundaryView"]
          "cells": Array<components['schemas']["StructuralMatrixCellView"]>
        }
    "StrategyOverviewCapabilities": {
          "evaluation_metrics_available": boolean
          "d3_status_available": boolean
          "best_strategy_ranking_available": boolean
          "unavailable_reason_codes": Array<string>
        }
    "StrategyOverviewItem": {
          "strategy_id": string
          "display_name": string
          "version": string
          "supported_lottery_types": Array<components['schemas']["LotteryType"]>
          "minimum_history": number
          "lifecycle_status": components['schemas']["LifecycleStatus"]
          "executable": boolean
          "provenance": Array<string>
        }
    "StrategyOverviewResponse": {
          "items": Array<components['schemas']["StrategyOverviewItem"]>
          "summary": components['schemas']["StrategyOverviewSummary"]
          "capabilities": components['schemas']["StrategyOverviewCapabilities"]
        }
    "StrategyOverviewSummary": {
          "total": number
          "executable_count": number
          "metadata_only_count": number
          "lifecycle_counts": Record<string, number>
          "lottery_type_counts": Record<string, number>
        }
    "StrategyView": {
          "strategy_id": string
          "display_name": string
          "version": string
          "supported_lottery_types": Array<components['schemas']["LotteryType"]>
          "minimum_history": number
          "lifecycle_status": components['schemas']["LifecycleStatus"]
          "executable": boolean
        }
    "StructuralCaseId": "NATIVE_BIG_LOTTO" | "NATIVE_DAILY_539" | "NATIVE_POWER_LOTTO_ZONE1"
    "StructuralLottery": "BIG_LOTTO" | "DAILY_539" | "POWER_LOTTO_ZONE1"
    "StructuralMatrixAuthoritySourcesView": {
          "metric_surface": components['schemas']["SourceReferenceView"]
          "matrix": components['schemas']["SourceReferenceView"]
          "ledger": components['schemas']["SourceReferenceView"]
        }
    "StructuralMatrixAuthorityView": {
          "kind": string
          "source_head": string
          "source_tree": string
          "sources": components['schemas']["StructuralMatrixAuthoritySourcesView"]
        }
    "StructuralMatrixCellView": {
          "row_id": string
          "case_id": components['schemas']["StructuralCaseId"]
          "lottery": components['schemas']["StructuralLottery"]
          "method_id": components['schemas']["StructuralMethodId"]
          "ticket_count": number
          "method_objective": string
          "source_status": components['schemas']["StructuralSourceStatus"]
          "measurement_status": components['schemas']["StructuralMeasurementStatus"]
          "value": components['schemas']["StructuralMatrixValueView"] | null
          "portfolio_sha256": string | null
          "unavailable_reason": string | null
          "local_optimum_status": string | null
        }
    "StructuralMatrixClaimBoundaryView": {
          "historical_outcomes_used": boolean
          "historical_success_rate_claimed": boolean
          "ranking_score_claimed": boolean
          "global_optimum_claimed": boolean
          "cross_lottery_normalization": string
        }
    "StructuralMatrixMetricView": {
          "metric_id": string
          "definition": string
          "unit": string
          "draw_distribution": string
          "exactness": string
        }
    "StructuralMatrixValueView": {
          "numerator": string
          "denominator": string
        }
    "StructuralMeasurementStatus": "MEASURED" | "NOT_APPLICABLE" | "UNAVAILABLE"
    "StructuralMethodId": "CYCLIC_SIDON_SHIFT_V1" | "GREEDY_MIN_OVERLAP_V1" | "GREEDY_MINMAX_THEN_SUM_OVERLAP_V1" | "GREEDY_MINMAX_SUM_THEN_REUSE_DISPERSION_V1" | "CANDIDATE_LOW_OVERLAP_V1" | "RESTART_GREEDY_SWAP_COVERAGE_SEARCH_V1" | "REFERENCE_E_BEST_1EXCHANGE_EXACT_COVERAGE_V1" | "ITERATIVE_EXACT_1EXCHANGE_REFINEMENT_V1" | "B649_CANDIDATE_SET_LOW_OVERLAP_V1" | "B649_CANDIDATE_SET_EXPOSURE_BALANCED_V1" | "B649_CANDIDATE_SET_HYBRID_DIVERSITY_V1" | "HARD_DIV_PAIRWISE_OVERLAP_R1" | "HARD_DIV_PAIRWISE_OVERLAP_R2" | "ITERATIVE_EXACT_1EXCHANGE_EXPECTED_MAX_V1"
    "StructuralSourceStatus": "MEASURED" | "REUSED_VERIFIED" | "NOT_APPLICABLE" | "NOT_RUN"
    "StructuralTicketCount": 2 | 3 | 5 | 10 | 20
    "T539CoverageBlockedView": {
          "strategy_id": string
          "reason_code": string
          "reason": string
        }
    "T539CoverageExecutedView": {
          "strategy_id": string
          "strategy_version": string
          "native_ticket_count": number
          "min_history": number
          "selection_reason": string
        }
    "T539CoverageLedgerResponse": {
          "run_id": string
          "executed": Array<components['schemas']["T539CoverageExecutedView"]>
          "blocked": Array<components['schemas']["T539CoverageBlockedView"]>
          "coverage_complete": boolean
        }
    "T539DrawPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["T539DrawView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "T539DrawView": {
          "draw_id": string
          "draw_date": string
          "winning_numbers": Array<number>
        }
    "T539HitDistributionView": {
          "value": number
          "count": number
        }
    "T539MetricsResponse": {
          "run_id": string
          "strategy_id": string | null
          "target_count": number
          "ticket_count": number
          "winning_ticket_count": number
          "winning_target_count": number
          "hit_distribution": Array<components['schemas']["T539HitDistributionView"]>
          "prize_tier_counts": Array<components['schemas']["T539PrizeTierCountView"]>
          "first_target_draw_date": string | null
          "last_target_draw_date": string | null
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "T539PrizeTierCountView": {
          "prize_tier": string
          "count": number
        }
    "T539RankingPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["T539RankingView"]>
          "disclaimer"?: string
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "T539RankingView": {
          "run_id": string
          "rank": number
          "strategy_id": string
          "strategy_version": string
          "native_ticket_count": number
          "eligible_target_count": number
          "winning_target_count": number
          "winning_target_rate": number
          "total_ticket_count": number
          "winning_ticket_count": number
          "ticket_winning_rate": number
          "prize_tier_counts": Array<components['schemas']["T539PrizeTierCountView"]>
          "highest_prize_tier_achieved": string | null
          "first_eligible_draw": string | null
          "last_eligible_draw": string | null
          "prize_rule_version": string
          "prize_rule_provenance": string
        }
    "T539ReplayPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["T539ReplayView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "T539ReplayView": {
          "target_id": string
          "run_id": string
          "strategy_id": string
          "strategy_version": string
          "target_draw_id": string
          "target_draw_date": string | null
          "cutoff_draw_id": string | null
          "cutoff_draw_date": string | null
          "status": string
          "native_ticket_count": number
          "history_length": number | null
          "reason_type": string | null
          "reason": string | null
          "target_success": boolean | null
          "tickets": Array<components['schemas']["T539TicketView"]>
        }
    "T539RunPageResponse": {
          "items": Array<components['schemas']["T539RunView"]>
          "total_count": number
          "limit": number
          "offset": number
        }
    "T539RunView": {
          "run_id": string
          "schema_version": string
          "lottery_type": string
          "source_endpoint": string
          "source_sha256": string
          "as_of_date": string
          "adapter_source_commit": string
          "strategy_set_fingerprint": string
          "status": string
          "strategy_count": number
          "draw_count": number
          "eligible_target_count": number
          "ticket_count": number
          "failure_count": number
          "first_draw_id": string | null
          "first_draw_date": string | null
          "last_draw_id": string | null
          "last_draw_date": string | null
        }
    "T539StrategyPageResponse": {
          "run_id": string
          "items": Array<components['schemas']["T539StrategyView"]>
          "total_count": number
          "limit": number
          "offset": number
          "selection_end_draw_id": string
          "hidden_draw_count": number
        }
    "T539StrategyView": {
          "run_id": string
          "strategy_id": string
          "strategy_version": string
          "native_ticket_count": number
          "min_history": number
          "first_eligible_target_draw_id": string | null
          "expected_target_draw_count": number
          "processed_target_draw_count": number
          "successful_target_draw_count": number
          "failed_target_draw_count": number
          "status": string
          "ticket_count": number
          "winning_ticket_count": number
          "hit_distribution": Array<components['schemas']["T539HitDistributionView"]>
          "first_target_draw_date": string | null
          "last_target_draw_date": string | null
        }
    "T539TicketView": {
          "ticket_position": number
          "predicted_numbers": Array<number>
          "actual_numbers": Array<number>
          "hit_numbers": Array<number>
          "hits": number
          "is_winner": boolean
          "prize_tier": string | null
          "prize_tier_order": number | null
          "prize_amount": number | null
        }
    "TicketCount": 10 | 15 | 20
    "TierCountView": {
          "tier_id": string
          "tier_order": number
          "count": number
        }
    "WindowDefinitionView": {
          "window_kind": string
          "requested_target_count": number | null
          "selection": string
          "window_role": string
        }
    "WindowEvaluationStatus": "COMPLETE" | "INSUFFICIENT_DRAWS" | "NO_ELIGIBLE_DRAWS"
    "WindowKind": "FULL_HISTORY" | "LONG" | "MEDIUM" | "SHORT"
    "WindowRole": "REFERENCE_ONLY" | "PRIMARY_EVIDENCE" | "STABILITY_CONFIRMATION" | "DEGRADATION_VETO" | "PROMOTION_FILTER"
  }
}
