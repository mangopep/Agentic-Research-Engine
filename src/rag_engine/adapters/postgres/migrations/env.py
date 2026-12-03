"""Runs inside the transaction that `migrate` opened."""

from alembic import context

# Alembic provides `config` while it runs this file. A plain import must do nothing.
if hasattr(context, "config"):
    context.configure(connection=context.config.attributes["connection"])
    with context.begin_transaction():
        context.run_migrations()
