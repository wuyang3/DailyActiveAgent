"""Query visible Settings results using the session UI profile and phone evidence."""

import asyncio

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Target
from phone_agent.perception.matching import matching_elements

APP = "com.android.settings"


def target(page, element):
    return {"app_id": APP, "page_id": page, "element_id": element}


def elements(runtime, observation, page_id, element_id):
    page = next(page for page in runtime._ui(APP).pages if page.page_id == page_id)
    spec = next(element for element in page.elements if element.element_id == element_id)
    return matching_elements(
        observation.elements,
        Target.model_validate(target(page_id, element_id)),
        spec.locators,
        observation=observation,
    )


def read_results(runtime, observation, query, expected_title):
    """Read configured fields and titles from the Runtime's acquired resources."""
    fields = elements(runtime, observation, "settings_search", "query")
    lists = elements(runtime, observation, "settings_search", "result_list")
    if (
        observation.app_package not in {None, APP}
        or observation.page_id not in {None, "settings_search"}
        or len(fields) > 1
        or len(lists) > 1
        or len(fields) == 1
        and fields[0].text != query
    ):
        return "changed", [], ""
    if observation.page_id != "settings_search" or len(fields) != 1 or len(lists) != 1:
        return "pending", [], ""

    area = lists[0].bounds

    def in_list(element):
        x, y = element.bounds.center
        return bool(element.text.strip()) and area.left <= x < area.right and area.top <= y < area.bottom

    titles = [
        element
        for element in elements(runtime, observation, "settings_search", "result_title")
        if in_list(element)
    ]
    if not any(element.text == expected_title for element in titles):
        # OCR has no resource IDs. Read only the requested title inside the
        # observed list; adjacent summaries and unrelated text are not titles.
        titles.extend(
            element
            for element in matching_elements(
                [element for element in observation.elements if element.source == "T1"],
                Target(app_id=APP, text=expected_title),
                (),
                observation=observation,
            )
            if in_list(element)
        )
    titles.sort(key=lambda element: (element.bounds.top, element.bounds.left))
    rows = [{"title": element.text, "bounds": element.bounds.model_dump(mode="json")} for element in titles]
    source = "+".join(sorted({element.source for element in [*fields, *lists, *titles]}))
    state = "ready" if any(row["title"] == expected_title for row in rows) else "pending"
    return state, rows, source


async def run(runtime, params):
    query = params.get("query")
    expected_title = params.get("expected_title", query)
    if (
        set(params) - {"query", "expected_title"}
        or not isinstance(query, str)
        or not 1 <= len(query.strip()) <= 100
        or not isinstance(expected_title, str)
        or not expected_title.strip()
    ):
        raise AgentError("E_SKILL_PARAMS", "query and expected_title must be nonempty strings")
    steps = []

    async def act(name, request):
        result = await runtime.act(request)
        steps.append({"step": name, **result})
        return result.get("status") == "success" and result.get("verification") == "confirmed"

    def halted(step):
        return {"status": steps[-1]["status"], "failed_step": step, "steps": steps}

    initial = await runtime.observe(APP)
    if initial.page_id == "settings_home":
        if not elements(runtime, initial, "settings_home", "search_entry"):
            if not await act(
                "scroll_to_search",
                {
                    "action_type": "scroll",
                    "target": {"app_id": APP, "page_id": "settings_home"},
                    "direction": "up",
                    "expected_change": {"type": "text_present", "value": "搜索设置项"},
                },
            ):
                return halted("scroll_to_search")
        if not await act(
            "open_search",
            {
                "action_type": "tap",
                "target": target("settings_home", "search_entry"),
                "expected_change": {"type": "element_focused", "target": target("settings_search", "query")},
            },
        ):
            return halted("open_search")
    elif initial.page_id != "settings_search":
        return {"status": "failed", "error": "E_SKILL_PRECONDITION", "page_id": initial.page_id}

    if not await act(
        "enter_query",
        {
            "action_type": "type_text",
            "target": target("settings_search", "query"),
            "text": query,
            "clear_first": True,
            "expected_change": {
                "type": "text_equals",
                "value": query,
                "target": target("settings_search", "query"),
            },
        },
    ):
        return halted("enter_query")

    after_id = steps[-1].get("observations", {}).get("after")
    after = runtime.session.observations.get(after_id)

    def ready(observation):
        return read_results(runtime, observation, query, expected_title)[0] != "pending"

    for attempt in range(3):
        observed = await runtime.observe(
            APP,
            page_id="settings_search",
            initial=after if attempt == 0 else None,
            accept=ready,
            purpose="business",
        )
        state, results, source = read_results(runtime, observed, query, expected_title)
        if state == "changed":
            return {"status": "failed", "error": "E_SEARCH_STATE_CHANGED", "steps": steps}
        if state == "ready":
            break
        if attempt < 2:
            await asyncio.sleep(0.3)
    else:
        return {
            "status": "failed",
            "error": "E_RESULTS_UNCONFIRMED",
            "query": query,
            "expected_title": expected_title,
            "visible_results": results,
            "observation_id": observed.observation_id,
            "screenshot_ref": observed.screenshot_ref,
            "steps": steps,
        }

    readback = {
        "query": query,
        "expected_title": expected_title,
        "visible_results": results,
        "scope": "current_observation",
        "source": source,
        "observation_id": observed.observation_id,
        "screenshot_ref": observed.screenshot_ref,
    }
    if not await act(
        "return_home",
        {
            "action_type": "tap",
            "target": target("settings_search", "cancel"),
            "expected_change": {"type": "page_id", "value": "settings_home"},
        },
    ):
        return {**halted("return_home"), "readback": readback}
    return {
        "status": "success",
        "session_id": runtime.session.session_id,
        "readback": readback,
        "final_page": "settings_home",
        "steps": steps,
    }
