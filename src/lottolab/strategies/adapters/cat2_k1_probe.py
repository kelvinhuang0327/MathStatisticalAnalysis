"""Temporary executable strategy used only by CAT2 K1 validation."""

from lottolab.strategies.adapters.biglotto_selected import BigLottoP02BetBet1Adapter


class Cat2K1ProbeAdapter(BigLottoP02BetBet1Adapter):
    strategy_id = "cat2_k1_fake_probe"
    strategy_name = "CAT2 K1 fake probe"
    strategy_version = "v1.0"
