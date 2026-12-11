import os
from hypothesis import HealthCheck, Phase, settings
# ci (default): the same inputs every run, so a required check never goes red at random; no per-example deadline,
# so a slow runner can't fail an example; no database, since CI runners start empty anyway
settings.register_profile("ci", max_examples=100, derandomize=True, deadline=None, database=None,
                          suppress_health_check=[HealthCheck.too_slow])
# explore: new random inputs every run, many more of them: on request only, never in CI. derandomize=False said
# outright: where CI or GITHUB_ACTIONS is set, Hypothesis derandomizes a profile that doesn't say, and every seed
# would try the same inputs
settings.register_profile("explore", max_examples=5000, derandomize=False, deadline=None, database=None,
                          print_blob=True)
# mutation: ci without shrinking, for step 3. The same inputs as ci, so the same verdicts, sooner
settings.register_profile("mutation", parent=settings.get_profile("ci"), phases=set(Phase) - {Phase.shrink})
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
