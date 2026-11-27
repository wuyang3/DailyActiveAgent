"""Pure merging of a session's public locators and device overrides."""

from __future__ import annotations

from .models import AppOverride, EffectiveLocators, Page, Tier


def resolve_t0_dump_mode(override: AppOverride | None, page_id: str | None = None) -> str:
    """An explicit page mode overrides its App default; unknown pages use the default."""
    if override is None:
        return AppOverride().default_t0_dump_mode
    return override.page_t0_dump_mode.get(page_id, override.default_t0_dump_mode)


def t0_read_allowed(override: AppOverride | None, page_id: str | None = None) -> bool:
    """App/page collection permission, independent of element locating order."""
    if override is None:
        return True
    policies = [override.default_locator_policy]
    if page_id is not None:
        policies.append(override.page_locator_policy.get(page_id))
    return all(policy is None or "T0" in policy for policy in policies)


def resolve_order(
    override: AppOverride | None, page_id: str | None = None, element_id: str | None = None
) -> list[Tier]:
    """Element > page > app > defaults, respecting app/page T0 collection bans."""
    order: list[Tier] = ["T0", "T1", "T4"]
    if override is None:
        return order
    app_policy = override.default_locator_policy
    page_policy = override.page_locator_policy.get(page_id) if page_id is not None else None
    element_policy = (
        override.locator_policy.get(page_id, {}).get(element_id)
        if page_id is not None and element_id is not None
        else None
    )
    for policy in (app_policy, page_policy, element_policy):
        if policy is not None:
            order = list(policy)
    if any(policy is not None and "T0" not in policy for policy in (app_policy, page_policy)):
        order = [tier for tier in order if tier != "T0"]
    return order


def resolve(
    page: Page | None,
    override: AppOverride | None,
    element_id: str | None = None,
    *,
    page_id: str | None = None,
) -> EffectiveLocators:
    order = resolve_order(override, page.page_id if page is not None else page_id, element_id)
    if page is None or element_id is None:
        return EffectiveLocators(order=order)

    structural = []
    if override is not None:
        structural.extend(override.locator_overrides.get(page.page_id, {}).get(element_id, []))
    element = next((element for element in page.elements if element.element_id == element_id), None)
    if element is not None:
        structural.extend(element.locators)

    # Device-specific candidates precede the public fallback; preserve each order.
    seen = set()
    unique = []
    for locator in structural:
        region = locator.region
        key = (
            locator.strategy,
            locator.value,
            locator.text_match,
            (region.left, region.top, region.right, region.bottom) if region is not None else None,
            locator.relative_offset,
        )
        if key not in seen:
            seen.add(key)
            unique.append(locator.model_copy(deep=True))

    coordinate = None
    if override is not None:
        coordinate = override.coordinate_overrides.get(page.page_id, {}).get(element_id)
    # Matching fingerprint/layout/keyboard/scroll conditions requires an Observation
    # and is checked by perception. Never expose an already stale coordinate.
    if coordinate is not None and (coordinate.stale or coordinate.conditions.page_id != page.page_id):
        coordinate = None
    return EffectiveLocators(
        structural=unique,
        coordinate_fallback=coordinate.model_copy(deep=True) if coordinate is not None else None,
        order=order,
    )
