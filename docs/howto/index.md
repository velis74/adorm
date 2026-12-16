# How-to guides

Recipes for specific tasks:

| Guide | Task |
|---|---|
| [Multiple database users](./multiple-database-users) | one login account, the user's `role` as a connection option of a profile or of the `on_acquire` hook |
| [Schema per tenant](./schema-per-tenant) | a session per tenant schema with `SchemaTenancy`, tenant tables refused without a tenant, e.g. with django-tenants |
| [Writing a driver](./writing-a-driver) | executing adorm operations on another ORM or database |
| [Generating models](./generating-models) | writing adorm models from Django models with `adorm generate`, and checking them in CI |
| [Own expressions](./own-expressions) | functions, lookups and transforms with SQL templates, translations for the Django drivers, SQLite functions |
| [Validating input](./validating-input) | form or API input validated with Django's error codes: `model_construct()` and `full_clean()`, whole records or some fields |
