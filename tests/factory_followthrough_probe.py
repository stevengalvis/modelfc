def remaining_attempts(limit: int, used: int) -> int:
    return max(limit - used, 0)
