import os
from hypothesis import HealthCheck, settings
# ci (default): the same inputs every run, so a required check never goes red at random; no per-example deadline,
# so a slow runner can't fail an example; no database, since CI runners start empty anyway
settings.register_profile("ci", max_examples=100, derandomize=True, deadline=None, database=None,
                          suppress_health_check=[HealthCheck.too_slow])
# explore: new random inputs every run, many more of them: on request only, never in CI
settings.register_profile("explore", max_examples=5000, deadline=None, database=None, print_blob=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
