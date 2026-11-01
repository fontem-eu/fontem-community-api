"""Ask Dargle: a question typed into the search bar, answered by the assistant.

The search bar keeps its keyword results. What this package adds is the
decision whether a query deserves an answer (`routing`), the harness each kind
of answer runs in (`harness`), and what is made of the answer once the turn is
over: the figures checked against the tool results (`grounding`) and, for a
signed-in user, a draft data story (`story_writer`). `service` puts them
together around one ordinary assistant turn.
"""
