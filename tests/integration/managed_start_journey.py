"""Compose guarded managed start and personal attach through actual Worker HTTP."""

from ai_dev_browser.core import js_evaluate


async def managed_personal_roundtrip(
    invoke, personal, selected, url, *, headless, nonce
):
    def epochs(reply):
        return {key: reply["session"][key] for key in ("controlEpoch", "targetEpoch")}

    async def state():
        return await invoke({"kind": "state"})

    async def evaluate(expression):
        current = await state()
        returned = await invoke({"kind": "return", **epochs(current)})
        try:
            reply = await invoke(
                {
                    "kind": "command",
                    "method": "Runtime.evaluate",
                    "params": {"expression": expression, "returnByValue": True},
                    **epochs(returned),
                },
                ai=True,
            )
            return reply["result"]["result"]["value"]
        finally:
            await invoke({"kind": "take", **epochs(await state())})

    launch = {"kind": "start", "isHeadless": headless, "transport": "cdp"}
    original = await state()
    assert original["session"]["capabilities"]["managedStartWithEpochs"] is True
    try:
        stale = await invoke(
            {
                **launch,
                **epochs(original),
                "controlEpoch": epochs(original)["controlEpoch"] + 1,
            },
            expected=409,
        )
        assert stale["error"] == "stale_browser_operation"
        unchanged = await state()
        assert epochs(unchanged) == epochs(original)
        assert (
            unchanged["session"]["browserSessionId"]
            == original["session"]["browserSessionId"]
        )
        assert unchanged["session"]["capabilities"]["managedStartWithEpochs"] is True
        started = await invoke({**launch, **epochs(original)})
        managed_id = started["session"]["profileId"]
        browser_id = started["session"]["browserSessionId"]
        assert started["session"]["isHeadless"] is headless
        assert started["session"]["capabilities"]["managedStartWithEpochs"] is False
        active = await invoke({**launch, **epochs(started)}, expected=409)
        assert active["error"] == "browser_managed_start_unavailable"
        assert (await state())["session"]["browserSessionId"] == browser_id
        await invoke({"kind": "navigate", "url": url, **epochs(started)})
        cookie = await evaluate(
            f"document.cookie='managed_login={nonce}; Path=/; Max-Age=86400';document.cookie"
        )
        assert "managed_login=" + nonce in cookie and "personal_login=" not in cookie
        stopped = await invoke({"kind": "stop", **epochs(await state())})
        assert stopped["session"]["capabilities"]["managedStartWithEpochs"] is True

        attached = await invoke(
            {"kind": "connect-existing-extension", **selected, **epochs(stopped)}
        )
        assert (
            attached["session"]["personalExtension"]["profileId"]
            == selected["profileId"]
        )
        assert (
            attached["session"]["capabilities"]["existingExtensionEpochCheck"] is True
        )
        assert attached["session"]["capabilities"]["managedStartWithEpochs"] is False
        personal_id = attached["session"]["browserSessionId"]
        blocked = await invoke({**launch, **epochs(attached)}, expected=409)
        assert blocked["error"] == "browser_managed_start_unavailable"
        assert (await state())["session"]["browserSessionId"] == personal_id
        detached = await invoke(
            {"kind": "disconnect-existing-extension", **epochs(await state())}
        )
        assert detached["session"]["capabilities"]["managedStartWithEpochs"] is True
        personal_cookie = (
            await personal.call(js_evaluate, expression="document.cookie")
        )["result"]
        assert (
            "personal_login=" + nonce in personal_cookie
            and "managed_login=" not in personal_cookie
        )

        reopened = await invoke({**launch, **epochs(detached)})
        assert reopened["session"]["profileId"] == managed_id
        await invoke({"kind": "navigate", "url": url, **epochs(reopened)})
        retained_cookie = await evaluate("document.cookie")
        assert (
            "managed_login=" + nonce in retained_cookie
            and "personal_login=" not in retained_cookie
        ), retained_cookie
        return {
            "staleManagedStartRefused": True,
            "runningManagedStartRefused": True,
            "personalManagedStartRefused": True,
            "managedProfileId": managed_id,
            "managedCookieSurvivedStopPersonalSwitchAndReopen": True,
            "personalCookieAndNativeBrowserRetained": True,
            "isHeadless": headless,
            "fixtureHostAuthority": True,
            "productAcceptance": False,
        }
    finally:
        current = await state()
        if current["session"]["personalExtension"] is not None:
            current = await invoke(
                {"kind": "disconnect-existing-extension", **epochs(current)}
            )
        if current["session"]["state"] != "stopped":
            await invoke({"kind": "stop", **epochs(current)})
