"""Journal business services expose domain operations and own their SQL.

Put new business queries and JournalDBService calls in the owning service.
Web handlers, tools, and background jobs call these business operations.
"""