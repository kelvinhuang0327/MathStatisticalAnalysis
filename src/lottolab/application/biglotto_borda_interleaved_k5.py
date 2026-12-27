"""Big Lotto K5 with equal-weight Borda ranks 1-10 and an interleaved 13-30 tail."""

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_consensus_k5 import combine_first_ten
from lottolab.application.biglotto_cross_k5 import weighted_first_ten
from lottolab.application.biglotto_rank30_k5 import RANKED_NUMBER_COUNT
from lottolab.application.biglotto_tail_blocks_k5 import (
    InterleavedRank30TailK5,
    tickets_from_interleaved_ranked_tail,
)
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import CausalDrawRow, RejectPrediction


class BordaInterleavedTailK5(InterleavedRank30TailK5):
    """Keep fused ranks 11-12 in ticket two and allocate before sorting tickets."""

    strategy_id = "research_cwmc_borda10_interleaved_tail_k5_r8"
    strategy_name = "大樂透 K5 等權 Borda 前十與交錯後三注"
    strategy_version = "CWMC_BORDA10_INTERLEAVED_TAIL_V1"

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        if self._target is None:
            raise RejectPrediction("Borda interleaved K5 requires a target issue")
        # The weighted parent checks the complete chronology before taking its window.
        weighted = weighted_first_ten(history, str(self._target))
        recent = tuple(row.numbers for row in history[-self.min_history :])
        ranked = ranker.calculate_fused_number_ranking(
            recent, len(recent)
        ).ORDERED_NUMBERS[:RANKED_NUMBER_COUNT]
        first = combine_first_ten(weighted, ranked)
        return tickets_from_interleaved_ranked_tail((*first, *ranked[len(first) :]))
