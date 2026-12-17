# Validating input

::: info Status
The [Django driver](/topics/django-driver) and the [native PostgreSQL driver](/topics/postgresql-driver) run
`full_clean()` as Django's `Model.full_clean()`. A driver that does not declare the `full_clean` operation raises
`NotSupportedError`.
:::

This recipe validates input from a form or an API request with the target's validation, so the errors carry the
codes and params of Django's fields (`"blank"`, `"max_length"`, `"invalid_choice"` …) instead of pydantic's:

- `Model.model_construct(**values)` builds the instance without pydantic's validation;
- [`await instance.full_clean()`](/ref/models#full-clean-exclude-none-validate-unique-true-validate-constraints-true)
  validates and converts the values as the target does before a save.

The constructor of a generated model validates with pydantic: `Member(first_name="x" * 61, ...)` raises pydantic's
`ValidationError` with the type `string_too_long`. `model_construct()` followed by `full_clean()` is the supported way
to validate values that may be wrong. The examples use a `Member` model with `first_name` and `last_name`
(`max_length=60`), a unique `email`, `level` (choices `beginner`, `intermediate`, `advanced`) and `joined` (a date and
time).

## 1. Validate a whole record

`values` holds the input as it arrives, strings included. The fields it lacks have the target's defaults. Errors
raise `adorm.ValidationError` with `error_dict`: each error has Django's `message`, `code` and `params`.

```python
import adorm

values = {
    "first_name": "Ana",
    "last_name": "x" * 61,
    "email": "ana.novak@example.com",
    "level": "expert",
    "joined": "2026-03-02T07:00:00+00:00",
}
try:
    await Member.model_construct(**values).full_clean()
except adorm.ValidationError as exc:
    errors = {name: [e.code for e in errors] for name, errors in exc.error_dict.items()}
    [too_long] = exc.error_dict["last_name"]
# errors == {"last_name": ["max_length"], "level": ["invalid_choice"]}
# too_long.params["limit_value"] == 60
```

## 2. Save the cleaned instance

Without errors the instance holds the cleaned values (Django's `to_python()`): `joined` is a `datetime`, not the
string from the input. `save()` writes the instance.

```python
member = Member.model_construct(**{**values, "last_name": "Novak", "level": "advanced"})
await member.full_clean()
joined = member.joined                  # datetime.datetime(2026, 3, 2, 7, 0, tzinfo=datetime.timezone.utc)
await member.save()
```

## 3. Validate some fields only

`exclude` lists every field the input does not hold, so only the given fields are validated. `validate_unique=False`
and `validate_constraints=False` skip the checks that read the database. The model's `clean()` runs as well and sees
the target's defaults for the fields not given.

```python
update = {"last_name": "x" * 61}
try:
    await Member.model_construct(**update).full_clean(
        exclude=Member.model_fields.keys() - update.keys(), validate_unique=False, validate_constraints=False
    )
except adorm.ValidationError as exc:
    partial = exc.message_dict          # {"last_name": ["Ensure this value has at most 60 characters (it has 61)."]}
```

A foreign key's column (`club_id`) in `exclude` excludes the relation. A name in `values` that is not a field of the
model is not validated: `model_construct()` keeps it as an extra attribute.
