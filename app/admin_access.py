"""Owner-approved identities. Never derived from request parameters or profile fields."""

ADMIN_EMAILS = frozenset(
    {"reibyrei@gmail.com", "ooappiahagyeman@gmail.com", "nanakyeibaffour@gmail.com"}
)


def is_admin(person):
    return bool(
        person and not person.erased_at and person.email_proven_at and person.email in ADMIN_EMAILS
    )
