Message rehydration: `messages.py` `_rehydrate` now rebuilds **every**
tuple-typed field from its JSON round-trip form, not only nested-dataclass
fields. Chat `stop` sequences previously survived a reload as a list; they now
return to the tuple the engine expects, keeping a round-tripped session
byte-equivalent to the live one.