"""Helpers shared by the live RSI experiments (tests/llm_cases/live/test_live_rsi_*)."""


class BoundedGateway:
    """A finite group including proposer turns and every evaluator call."""

    def __init__(self, inner, maximum=20):
        self.inner, self.remaining, self.maximum = inner, maximum, maximum

    def spend(self):
        if self.remaining <= 0:
            raise RuntimeError(f'Single live RSI group reached {self.maximum} logical calls; no retry')
        self.remaining -= 1

    def converse(self, *args, **kwargs):
        self.spend()
        return self.inner.converse(*args, **kwargs)

    def call(self, *args, **kwargs):
        self.spend()
        return self.inner.call(*args, **kwargs)


def outcome(before, after, *, candidate):
    if not candidate:
        return 'no_change'
    if before.keys() != after.keys():
        raise ValueError("Different evaluation cases")
    changes = []
    for key, prior in before.items():
        current = after[key]
        if 'checks' in prior or 'checks' in current:
            if prior.get('checks', {}).keys() != current.get('checks', {}).keys():
                raise ValueError("Different evaluation checks")
            changes.extend((prior['checks'][c], current['checks'][c]) for c in prior['checks'])
        else:
            changes.append((all(prior['trials']), all(current['trials'])))
    if any(was and not now for was, now in changes):
        return 'regression'
    if any(not was and now for was, now in changes):
        return 'improved'
    return 'unchanged'
