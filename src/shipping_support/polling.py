"""
Look for something Jira may not show yet (its search can lag a few
seconds behind creates).
"""


def poll(lookup, attempts, interval, sleep, what):
    """
    Call `lookup()` up to `attempts` times, sleeping `interval` seconds
    before each try, and return its first truthy result (or None).

    A lookup that fails is logged and counts as "not found yet", never
    as an answer: callers must not act on a failed lookup.
    """

    for _ in range(attempts):
        sleep(interval)

        try:
            found = lookup()
        except Exception as error:
            print(f"  {what} failed, retrying: {error}")
            continue

        if found:
            return found

    return None
