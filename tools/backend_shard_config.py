"""Shared backend CI shard configuration."""

SHARD_COUNT = 6
SHARD_IDS = tuple(f"shard-{index}" for index in range(1, SHARD_COUNT + 1))
