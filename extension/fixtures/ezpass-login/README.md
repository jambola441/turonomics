# Login-page fixtures

Written by hand for `src/ezpass-session.test.ts`. None of them is a copy of a
real E-ZPass page, and none holds real account data: nobody here has seen the
site's login markup, so each is a plausible page of its kind. They pin how the
extension tells a login form it may submit from a page it must leave alone.

When the real markup is known, add it here (with every value replaced) and the
tests will say whether the detection still holds.
