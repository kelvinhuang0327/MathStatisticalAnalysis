"""Acceptance tests for the official Taiwan Lottery draw-data provider adapter."""

from __future__ import annotations

import json
import ssl
from datetime import date
from urllib.error import URLError

import pytest

from lottolab.application.draw_automation import (
    DrawProviderContractError,
    DrawProviderUnavailableError,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    API_BASE,
    DrawProviderTLSVerificationError,
    TaiwanLotteryDrawProvider,
)


def _envelope(result_key: str, rows: list[dict[str, object]]) -> bytes:
    return json.dumps({"rtCode": 0, "rtMsg": "OK", "content": {result_key: rows}}).encode("utf-8")


def _row(period: str, iso_date: str, numbers: list[object]) -> dict[str, object]:
    return {"period": period, "lotteryDate": iso_date, "drawNumberSize": numbers}


class _FakeTransport:
    def __init__(self, response: bytes | Exception) -> None:
        self._response = response
        self.requested_urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.requested_urls.append(url)
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def test_never_touches_the_network_by_default_construction() -> None:
    provider = TaiwanLotteryDrawProvider(transport=_FakeTransport(b"unused"))
    assert provider.provider_id
    assert provider.provider_version


def test_fetches_and_normalizes_big_lotto_draws() -> None:
    transport = _FakeTransport(
        _envelope("lotto649Res", [_row("113000060", "2026-07-16", [1, 49, 3, 24, 9, 17, 7])])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.BIG_LOTTO,
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
    )

    assert result.provider_id == "TAIWAN_LOTTERY_OFFICIAL_API"
    assert len(result.records) == 1
    record = result.records[0]
    assert record.lottery_type is LotteryType.BIG_LOTTO
    assert record.draw_number == "113000060"
    assert record.draw_date == date(2026, 7, 16)
    assert record.main_numbers == (1, 3, 9, 17, 24, 49)
    assert record.special_numbers == (7,)
    assert record.source_reference == "taiwanlottery:/Lottery/Lotto649Result:113000060"
    assert transport.requested_urls[0].startswith(f"{API_BASE}/Lottery/Lotto649Result?")
    assert "startMonth=2026-07" in transport.requested_urls[0]
    assert "endMonth=2026-07" in transport.requested_urls[0]


def test_accepts_official_integer_period_and_normalizes_it_to_text() -> None:
    transport = _FakeTransport(
        _envelope(
            "daily539Res",
            [
                {
                    "period": 115000198,
                    "lotteryDate": "2026-08-15T00:00:00",
                    "drawNumberSize": [12, 14, 21, 35, 37],
                }
            ],
        )
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.DAILY_539,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 16),
    )

    assert result.records[0].draw_number == "115000198"
    assert result.records[0].draw_date == date(2026, 8, 15)


def test_fetches_power_lotto_from_its_own_endpoint() -> None:
    transport = _FakeTransport(
        _envelope("superLotto638Res", [_row("113000042", "2026-07-10", [2, 4, 6, 8, 10, 12, 5])])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.POWER_LOTTO,
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
    )

    assert result.records[0].lottery_type is LotteryType.POWER_LOTTO
    assert result.records[0].special_numbers == (5,)
    assert transport.requested_urls[0].startswith(f"{API_BASE}/Lottery/SuperLotto638Result?")


def test_daily_539_has_no_special_number() -> None:
    transport = _FakeTransport(
        _envelope("daily539Res", [_row("113000900", "2026-07-05", [1, 2, 3, 4, 5])])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.DAILY_539,
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
    )

    assert result.records[0].main_numbers == (1, 2, 3, 4, 5)
    assert result.records[0].special_numbers == ()
    assert transport.requested_urls[0].startswith(f"{API_BASE}/Lottery/Daily539Result?")


def test_filters_rows_outside_the_requested_range() -> None:
    transport = _FakeTransport(
        _envelope(
            "lotto649Res",
            [
                _row("113000059", "2026-06-30", [1, 3, 9, 17, 24, 49, 7]),
                _row("113000060", "2026-07-16", [1, 3, 9, 17, 24, 49, 7]),
                _row("113000061", "2026-08-01", [1, 3, 9, 17, 24, 49, 7]),
            ],
        )
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.BIG_LOTTO,
        date_from=date(2026, 7, 1),
        date_to=date(2026, 7, 31),
    )

    assert [record.draw_number for record in result.records] == ["113000060"]


def test_raises_contract_error_on_non_json_body() -> None:
    provider = TaiwanLotteryDrawProvider(transport=_FakeTransport(b"not json"))

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


def test_raises_unavailable_on_nonzero_rt_code() -> None:
    body = json.dumps({"rtCode": 1, "rtMsg": "maintenance", "content": {}}).encode("utf-8")
    provider = TaiwanLotteryDrawProvider(transport=_FakeTransport(body))

    with pytest.raises(DrawProviderUnavailableError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


def test_raises_unavailable_on_transport_failure() -> None:
    provider = TaiwanLotteryDrawProvider(transport=_FakeTransport(OSError("network down")))

    with pytest.raises(DrawProviderUnavailableError) as raised:
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )
    assert str(raised.value) == "official Taiwan Lottery API is unavailable"


def test_raises_tls_verification_error_with_network_guidance() -> None:
    verification_error = ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
    verification_error.verify_message = (
        "CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate"
    )
    provider = TaiwanLotteryDrawProvider(
        transport=_FakeTransport(URLError(verification_error))
    )

    with pytest.raises(DrawProviderTLSVerificationError) as raised:
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )

    message = str(raised.value)
    assert verification_error.verify_message in message
    assert "TLS 憑證驗證失敗" in message
    assert "目前網路可能攔截 HTTPS" in message
    assert "公司防火牆" in message
    assert "請換網路後重跑" in message
    assert "不要關閉驗證或加入根憑證" in message


def test_raises_contract_error_on_missing_result_key() -> None:
    body = json.dumps({"rtCode": 0, "rtMsg": "OK", "content": {}}).encode("utf-8")
    provider = TaiwanLotteryDrawProvider(transport=_FakeTransport(body))

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


def test_raises_contract_error_on_short_number_list() -> None:
    transport = _FakeTransport(
        _envelope("lotto649Res", [_row("113000060", "2026-07-16", [1, 3, 9])])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


@pytest.mark.parametrize(
    ("lottery_type", "result_key", "numbers"),
    [
        pytest.param(
            LotteryType.BIG_LOTTO,
            "lotto649Res",
            [1, 3, 9, 17, 24, 49],
            id="big_lotto_missing_special_number",
        ),
        pytest.param(
            LotteryType.POWER_LOTTO,
            "superLotto638Res",
            [2, 4, 6, 8, 10, 12],
            id="power_lotto_missing_second_zone_number",
        ),
        pytest.param(
            LotteryType.BIG_LOTTO,
            "lotto649Res",
            [1, 3, 9, 17, 24, 49, 7, 50],
            id="big_lotto_oversized_array",
        ),
        pytest.param(
            LotteryType.POWER_LOTTO,
            "superLotto638Res",
            [2, 4, 6, 8, 10, 12, 5, 30],
            id="power_lotto_oversized_array",
        ),
        pytest.param(
            LotteryType.DAILY_539,
            "daily539Res",
            [1, 2, 3, 4, 5, 6],
            id="daily_539_extra_trailing_number",
        ),
    ],
)
def test_raises_contract_error_on_wrong_number_count(
    lottery_type: LotteryType, result_key: str, numbers: list[object]
) -> None:
    transport = _FakeTransport(
        _envelope(result_key, [_row("113000060", "2026-07-16", numbers)])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=lottery_type,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


def test_raises_contract_error_on_non_integer_numbers() -> None:
    transport = _FakeTransport(
        _envelope("lotto649Res", [_row("113000060", "2026-07-16", [1, 3, 9, 17, 24, "x", 7])])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 7, 1),
            date_to=date(2026, 7, 31),
        )


def _row_with_period(period: object, iso_date: str, numbers: list[object]) -> dict[str, object]:
    return {"period": period, "lotteryDate": iso_date, "drawNumberSize": numbers}


#: The real official API returns ``period`` as a JSON integer (spot-checked
#: live on 2026-08-16, e.g. ``115000079`` with no quotes), not a string.
REAL_SHAPED_NUMBERS: list[object] = [1, 49, 3, 24, 9, 17, 7]


def test_period_as_json_integer_parses_correctly_matching_real_api_shape() -> None:
    transport = _FakeTransport(
        _envelope("lotto649Res", [_row_with_period(115000079, "2026-08-14", REAL_SHAPED_NUMBERS)])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.BIG_LOTTO,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 31),
    )

    assert len(result.records) == 1
    record = result.records[0]
    assert record.draw_number == "115000079"
    assert record.main_numbers == (1, 3, 9, 17, 24, 49)
    assert record.special_numbers == (7,)
    assert record.source_reference == "taiwanlottery:/Lottery/Lotto649Result:115000079"


def test_period_as_string_remains_compatible() -> None:
    transport = _FakeTransport(
        _envelope(
            "lotto649Res", [_row_with_period("115000079", "2026-08-14", REAL_SHAPED_NUMBERS)]
        )
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result = provider.fetch_draws(
        lottery_type=LotteryType.BIG_LOTTO,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 31),
    )

    assert result.records[0].draw_number == "115000079"


@pytest.mark.parametrize(
    "invalid_period",
    [True, False, 115000079.0, None, {"period": 1}, [115000079]],
    ids=["true", "false", "float", "null", "dict", "list"],
)
def test_raises_contract_error_on_non_int_non_str_period(invalid_period: object) -> None:
    transport = _FakeTransport(
        _envelope(
            "lotto649Res", [_row_with_period(invalid_period, "2026-08-14", REAL_SHAPED_NUMBERS)]
        )
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 8, 1),
            date_to=date(2026, 8, 31),
        )


def test_raises_contract_error_on_empty_string_period() -> None:
    transport = _FakeTransport(
        _envelope("lotto649Res", [_row_with_period("   ", "2026-08-14", REAL_SHAPED_NUMBERS)])
    )
    provider = TaiwanLotteryDrawProvider(transport=transport)

    with pytest.raises(DrawProviderContractError):
        provider.fetch_draws(
            lottery_type=LotteryType.BIG_LOTTO,
            date_from=date(2026, 8, 1),
            date_to=date(2026, 8, 31),
        )


def test_fetch_draws_with_metadata_also_accepts_real_shaped_integer_period() -> None:
    row: dict[str, object] = _row_with_period(115000079, "2026-08-14", REAL_SHAPED_NUMBERS)
    row["drawNumberAppear"] = [7, 24, 17, 9, 3, 49, 1]
    row["sellAmount"] = 93928200
    row["totalAmount"] = 130683982
    row["jackpotAssign"] = {
        "prize": 18825389,
        "lastPrize": 78084190,
        "winnerCount": 0,
        "perPrize": 0,
    }
    transport = _FakeTransport(_envelope("lotto649Res", [row]))
    provider = TaiwanLotteryDrawProvider(transport=transport)

    result, metadata = provider.fetch_draws_with_metadata(
        lottery_type=LotteryType.BIG_LOTTO,
        date_from=date(2026, 8, 1),
        date_to=date(2026, 8, 31),
    )

    assert result.records[0].draw_number == "115000079"
    assert result.records[0].main_numbers == (1, 3, 9, 17, 24, 49)
    assert len(metadata) == 1
    assert metadata[0].draw_number == "115000079"
    assert metadata[0].draw_number_appear == (7, 24, 17, 9, 3, 49, 1)
    assert metadata[0].jackpot_prize == 18825389
    assert metadata[0].jackpot_last_prize == 78084190
    assert metadata[0].sell_amount == 93928200
