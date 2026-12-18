"""ROM-independent checks for the proposed shared v1 transport boundary."""

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError
from test_match_observation import decode
from test_state_validation import memory as memory  # noqa: PLC0414 -- re-export pytest fixture

from aw2_lab.api_contract import (
    VERIFIED_CONFIGURATION,
    CapabilitiesResponse,
    CloseMatchRequest,
    ConfigurationOptions,
    CreateMatchRequest,
    DebugButtonsRequest,
    DebugMemoryReadRequest,
    DebugMemoryWriteRequest,
    FeatureAvailability,
    GameplayCommandRequest,
    IssueInvitationRequest,
    JoinSlotRequest,
    JoinSlotResponse,
    MatchConfiguration,
    PlayerPrincipal,
    Principal,
    RuleConfiguration,
    RuleOptions,
    SlotAuthorization,
    StateResponse,
    configuration_from_controller,
    default_players,
    summary_from_controller,
)
from aw2_lab.api_validation import (
    ERROR_HTTP_STATUS,
    ContractValidationError,
    configuration_to_controller,
    internal_error,
    map_error,
    resolve_configuration,
    validate_configuration,
    validation_error,
)
from aw2_lab.match_contract import (
    ActivateSuperPowerAction,
    Capabilities,
    ErrorBody,
    ErrorCode,
    FixedMatchConfiguration,
    InitialFundsGrant,
    MatchLifecycle,
    MatchRules,
    MatchSummary,
    PlayerSlot,
    PlayerSlotState,
    SlotStatus,
)
from aw2_lab.match_observation import MatchObservationTracker


def profile() -> dict:
    return VERIFIED_CONFIGURATION.model_dump(mode="json")


def summary() -> MatchSummary:
    return MatchSummary(
        match_id=uuid4(),
        revision=0,
        lifecycle=MatchLifecycle.SETUP,
        configuration=FixedMatchConfiguration(),
        slots=tuple(
            PlayerSlotState(slot=slot, status=SlotStatus.OPEN) for slot in tuple(PlayerSlot)[:2]
        ),
        created_at=datetime.now(UTC),
    )


def test_profile_round_trip_and_explicit_legacy_adapter() -> None:
    configuration = MatchConfiguration.model_validate_json(VERIFIED_CONFIGURATION.model_dump_json())
    assert validate_configuration(configuration) == VERIFIED_CONFIGURATION
    assert (
        configuration_from_controller(configuration_to_controller(configuration)) == configuration
    )
    old = FixedMatchConfiguration(rules=MatchRules(day_limit=20))
    converted = configuration_from_controller(old)
    assert converted.rules.day_limit == 20
    assert configuration_to_controller(converted).rules.day_limit == 20


@pytest.mark.parametrize("capture_limit", [None, *range(12, 28)])
def test_capture_limits_round_trip_through_controller(capture_limit: int | None) -> None:
    configuration = MatchConfiguration.model_validate(
        dict(profile(), rules=dict(profile()["rules"], capture_limit=capture_limit))
    )
    assert configuration.rules.capture_limit == capture_limit
    assert MatchConfiguration.model_validate_json(configuration.model_dump_json()) == configuration
    assert configuration_to_controller(configuration).rules.capture_limit == capture_limit


@pytest.mark.parametrize("income", range(1000, 9501, 500))
@pytest.mark.parametrize("co_powers", [True, False])
def test_configurable_rule_values_round_trip(income: int, co_powers: bool) -> None:
    rules = dict(profile()["rules"], income_per_property=income, co_powers=co_powers)
    configuration = MatchConfiguration.model_validate(dict(profile(), rules=rules))
    durable = configuration_to_controller(configuration)
    assert durable.rules.starting_funds == income
    assert durable.rules.co_powers is co_powers
    assert configuration_from_controller(durable) == configuration


@pytest.mark.parametrize("capture_limit", [-1, 0, 1, 11, 28, 100, True, False, 12.0, "12", "off"])
def test_malformed_capture_limit_is_invalid(capture_limit: object) -> None:
    with pytest.raises(ValidationError) as caught:
        RuleConfiguration.model_validate(dict(profile()["rules"], capture_limit=capture_limit))
    error = validation_error(caught.value)
    assert error.response.error.code is ErrorCode.INVALID_REQUEST
    assert error.response.error.details["field_1"] == "capture_limit"


def test_capture_limit_is_required_and_legacy_storage_implies_off() -> None:
    rules = profile()["rules"]
    del rules["capture_limit"]
    with pytest.raises(ValidationError):
        RuleConfiguration.model_validate(rules)
    stored_data = FixedMatchConfiguration().model_dump(mode="json")
    del stored_data["rules"]["capture_limit"]
    stored = json.dumps(stored_data)
    legacy = FixedMatchConfiguration.model_validate_json(stored)
    converted = configuration_from_controller(legacy)
    assert converted.model_dump(mode="json")["rules"]["capture_limit"] is None
    assert configuration_to_controller(converted).rules.capture_limit is None


@pytest.mark.parametrize("day_limit", [None, 5, 20, 30, 99])
def test_day_limit_values_round_trip_through_controller(day_limit: int | None) -> None:
    configuration = MatchConfiguration.model_validate(
        dict(profile(), rules=dict(profile()["rules"], day_limit=day_limit))
    )
    assert configuration.rules.day_limit == day_limit
    assert MatchConfiguration.model_validate_json(configuration.model_dump_json()) == configuration
    assert configuration_to_controller(configuration).rules.day_limit == day_limit


@pytest.mark.parametrize("day_limit", [-1, 0, 1, 2, 3, 4, 100, True, False, 30.0, "30", "off"])
def test_malformed_day_limit_is_invalid(day_limit: object) -> None:
    with pytest.raises(ValidationError):
        RuleConfiguration.model_validate(dict(profile()["rules"], day_limit=day_limit))


@pytest.mark.parametrize("day_limit", [5, 20, 30, 99])
def test_stored_day_limits_translate_without_changing_their_values(day_limit: int) -> None:
    stored = FixedMatchConfiguration(rules=MatchRules(day_limit=day_limit)).model_dump_json()
    legacy = FixedMatchConfiguration.model_validate_json(stored)
    configuration = configuration_from_controller(legacy)
    assert configuration.rules.day_limit == day_limit
    assert legacy.model_dump_json() == stored
    assert configuration_to_controller(configuration).model_dump_json() == stored


@pytest.mark.parametrize("day_limit", [1, 2, 3, 4])
def test_legacy_short_day_limits_are_not_silently_changed(day_limit: int) -> None:
    legacy = FixedMatchConfiguration(rules=MatchRules(day_limit=day_limit))
    with pytest.raises(ValidationError):
        configuration_from_controller(legacy)
    assert legacy.rules.day_limit == day_limit


@pytest.mark.parametrize("weather", ["clear", "rain", "snow", "random"])
def test_weather_modes_round_trip_through_controller(weather: str) -> None:
    data = profile()
    data["rules"]["weather"] = weather
    configuration = MatchConfiguration.model_validate(data)
    assert configuration.rules.weather == weather
    assert MatchConfiguration.model_validate_json(configuration.model_dump_json()) == configuration
    assert configuration_to_controller(configuration).rules.starting_weather == weather
    assert (
        configuration_from_controller(configuration_to_controller(configuration)) == configuration
    )


@pytest.mark.parametrize("weather", ["Random", "storm", "", None, True, 0])
def test_malformed_weather_is_invalid(weather: object) -> None:
    with pytest.raises(ValidationError):
        RuleConfiguration.model_validate(dict(profile()["rules"], weather=weather))


def test_public_weather_rename_preserves_stored_controller_rules() -> None:
    # Persisted checkpoints and authorization ledgers keep their original shape.
    stored = FixedMatchConfiguration().model_dump(mode="json")
    assert stored["rules"]["starting_weather"] == "clear"
    assert "weather" not in stored["rules"]
    legacy = FixedMatchConfiguration.model_validate_json(
        FixedMatchConfiguration.model_validate(stored).model_dump_json()
    )
    converted = configuration_from_controller(legacy)
    assert converted.rules.weather == "clear"
    assert "starting_weather" not in converted.model_dump()["rules"]
    assert configuration_to_controller(converted).model_dump(mode="json") == stored
    rules = profile()["rules"]
    old_rules = dict(rules, starting_weather=rules["weather"])
    del old_rules["weather"]
    for data in (dict(rules, starting_weather="clear"), old_rules):
        with pytest.raises(ValidationError):
            RuleConfiguration.model_validate(data)


@pytest.mark.parametrize("change", ["team", "count"])
def test_known_unverified_combinations_are_unsupported(change: str) -> None:
    data = profile()
    if change == "team":
        data["players"][1]["team_id"] = "a"
    else:
        data["players"].append(dict(data["players"][0], slot="slot_3", color="green"))
    with pytest.raises(ContractValidationError) as caught:
        validate_configuration(MatchConfiguration.model_validate(data))
    assert caught.value.body.code is ErrorCode.UNSUPPORTED_FEATURE


def test_mixed_computer_seat_configuration_is_supported() -> None:
    data = profile()
    data["players"][1]["control"] = "computer"
    configuration = validate_configuration(MatchConfiguration.model_validate(data))
    assert [player.control for player in configuration.players] == ["external", "computer"]
    controller = configuration_to_controller(configuration)
    assert controller.computer_slots == (PlayerSlot.SLOT_2,)
    assert controller.external_slots == (PlayerSlot.SLOT_1,)
    assert configuration_from_controller(controller).players[1].control == "computer"


def test_all_computer_configuration_is_unsupported() -> None:
    data = profile()
    for player in data["players"]:
        player["control"] = "computer"
    with pytest.raises(ContractValidationError) as caught:
        validate_configuration(MatchConfiguration.model_validate(data))
    assert caught.value.body.code is ErrorCode.UNSUPPORTED_FEATURE


def test_legacy_external_both_documents_migrate_to_default_computer_slots() -> None:
    stored = json.dumps(
        {**FixedMatchConfiguration().model_dump(mode="json"), "control": "external_both"}
    )
    legacy = FixedMatchConfiguration.model_validate_json(stored)
    assert legacy.computer_slots == ()
    assert "control" not in legacy.model_dump(mode="json")
    with pytest.raises(ValidationError):
        FixedMatchConfiguration.model_validate_json(
            json.dumps({**FixedMatchConfiguration().model_dump(mode="json"), "control": "cpu"})
        )


def test_computer_seats_validate_unique_configured_slots() -> None:
    config = FixedMatchConfiguration(
        map_id="four_corners",
        player_3_co="sami",
        player_4_co="nell",
        computer_slots=(PlayerSlot.SLOT_2, PlayerSlot.SLOT_3),
    )
    assert config.computer_slot_numbers == (2, 3)
    assert config.external_slots == (PlayerSlot.SLOT_1, PlayerSlot.SLOT_4)
    with pytest.raises(ValidationError):
        FixedMatchConfiguration(map_id="bean_island", computer_slots=(PlayerSlot.SLOT_3,))
    with pytest.raises(ValidationError):
        FixedMatchConfiguration(
            map_id="bean_island", computer_slots=(PlayerSlot.SLOT_1, PlayerSlot.SLOT_1)
        )
    with pytest.raises(ValidationError):
        FixedMatchConfiguration(map_id="bean_island", computer_slots=tuple(PlayerSlot)[:2])


@pytest.mark.parametrize("field", ["map_id", "co_id"])
def test_unknown_identifiers_are_invalid(field: str) -> None:
    data = profile()
    if field == "map_id":
        data[field] = "unknown_map"
    else:
        data["players"][0][field] = "unknown_co"
    with pytest.raises(ContractValidationError) as caught:
        validate_configuration(MatchConfiguration.model_validate(data))
    assert caught.value.body.code is ErrorCode.INVALID_REQUEST


@pytest.mark.parametrize("change", ["slot", "color", "missing", "bool_integer", "string_bool"])
def test_malformed_configuration_is_rejected(change: str) -> None:
    data = profile()
    if change in {"slot", "color"}:
        data["players"][1][change] = data["players"][0][change]
    elif change == "missing":
        del data["rules"]["fog"]
    elif change == "bool_integer":
        data["rules"]["day_limit"] = True
    else:
        data["rules"]["fog"] = "false"
    with pytest.raises(ValidationError):
        MatchConfiguration.model_validate(data)


def test_creation_omission_is_distinct_from_null_and_complete_config() -> None:
    request_id = uuid4()
    assert CreateMatchRequest(request_id=request_id).configuration is None
    assert (
        resolve_configuration(CreateMatchRequest(request_id=request_id)) == VERIFIED_CONFIGURATION
    )
    assert CreateMatchRequest(
        request_id=request_id, configuration=VERIFIED_CONFIGURATION
    ).configuration
    with pytest.raises(ValidationError):
        CreateMatchRequest.model_validate({"request_id": request_id, "configuration": None})
    with pytest.raises(ValidationError):
        CreateMatchRequest.model_validate({"request_id": request_id, "configuration": {}})


@pytest.mark.parametrize("version", [True, 1.0, "1", 0, 2])
def test_contract_version_is_explicitly_v1(version: object) -> None:
    with pytest.raises(ValidationError):
        CreateMatchRequest.model_validate({"request_id": uuid4(), "contract_version": version})


@pytest.mark.parametrize("extra", ["credential", "match_id", "player_slot", "rom_path"])
def test_gameplay_identity_and_paths_cannot_be_supplied_in_body(extra: str) -> None:
    body = {"request_id": uuid4(), "expected_revision": 0, "action": {"kind": "end_turn"}}
    body[extra] = "untrusted"
    with pytest.raises(ValidationError):
        GameplayCommandRequest.model_validate(body)


@pytest.mark.parametrize("revision", [True, -1, 1.5, "1", 1 << 53])
def test_invalid_revisions(revision: object) -> None:
    with pytest.raises(ValidationError):
        GameplayCommandRequest.model_validate(
            {"request_id": uuid4(), "expected_revision": revision, "action": {"kind": "end_turn"}}
        )


def test_movement_path_bound_and_stationary_action() -> None:
    body = {
        "request_id": uuid4(),
        "expected_revision": 0,
        "action": {"kind": "move_wait", "unit_id": "1", "path": []},
    }
    assert GameplayCommandRequest.model_validate(body).action.path == ()
    body["action"]["path"] = [{"x": 0, "y": 0}] * 4097
    with pytest.raises(ValidationError):
        GameplayCommandRequest.model_validate(body)


def test_stationary_attack_action_contract() -> None:
    request = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {"kind": "attack", "unit_id": "1", "target": {"x": 1, "y": 2}},
        }
    )
    assert request.action.kind == "attack"
    assert "attack" in Capabilities().supported_actions


def test_normal_power_action_contract() -> None:
    request = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {"kind": "activate_normal_power"},
        }
    )
    assert request.action.kind == "activate_normal_power"
    assert "activate_normal_power" in Capabilities().supported_actions


def test_super_power_action_contract_is_distinct_and_supported() -> None:
    request = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {"kind": "activate_super_power"},
        }
    )
    assert isinstance(request.action, ActivateSuperPowerAction)
    assert "activate_super_power" in Capabilities().supported_actions
    assert "super_power_activation" not in Capabilities().unsupported_features


def test_silo_launch_action_contract_is_supported() -> None:
    request = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {
                "kind": "silo_launch",
                "unit_id": "1",
                "path": [],
                "target": {"x": 2, "y": 13},
            },
        }
    )
    assert request.action.kind == "silo_launch"
    assert "silo_launch" in Capabilities().supported_actions
    assert "missile_silo_use" in Capabilities().supported_features
    assert "missile_silo_use" not in Capabilities().unsupported_features


def test_transport_load_and_unload_action_contracts_are_bounded() -> None:
    load = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {
                "kind": "load",
                "unit_id": "cargo-1",
                "transport_id": "transport-1",
                "path": [],
            },
        }
    )
    assert load.action.kind == "load"
    unload = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {
                "kind": "unload",
                "transport_id": "transport-1",
                "path": [],
                "drops": [
                    {"unit_id": "cargo-1", "destination": {"x": 1, "y": 0}},
                    {"unit_id": "cargo-2", "destination": {"x": 0, "y": 1}},
                ],
            },
        }
    )
    assert unload.action.kind == "unload"
    assert "unload" in Capabilities().supported_actions
    body = unload.model_dump(mode="json")
    body["action"]["drops"].append({"unit_id": "cargo-3", "destination": {"x": 2, "y": 0}})
    with pytest.raises(ValidationError):
        GameplayCommandRequest.model_validate(body)


def test_join_action_requires_a_nonempty_bounded_path() -> None:
    body = {
        "request_id": uuid4(),
        "expected_revision": 0,
        "action": {"kind": "join", "unit_id": "1", "path": [{"x": 1, "y": 0}]},
    }
    request = GameplayCommandRequest.model_validate(body)
    assert request.action.kind == "join"
    assert "join" in Capabilities().supported_actions
    body["action"]["path"] = []
    with pytest.raises(ValidationError):
        GameplayCommandRequest.model_validate(body)


def test_supply_action_is_bounded_and_advertised_as_apc_resupply() -> None:
    body = {
        "request_id": uuid4(),
        "expected_revision": 0,
        "action": {"kind": "supply", "unit_id": "apc-1", "path": []},
    }
    request = GameplayCommandRequest.model_validate(body)
    assert request.action.kind == "supply"
    assert "supply" in Capabilities().supported_actions
    assert "apc_resupply" in Capabilities().supported_features
    assert "resupply" not in Capabilities().unsupported_features


@pytest.mark.parametrize(
    ("kind", "expected_feature"),
    [("dive", "diving_and_surfacing"), ("rise", "diving_and_surfacing")],
)
def test_submarine_mode_actions_are_bounded_and_advertised(
    kind: str, expected_feature: str
) -> None:
    request = GameplayCommandRequest.model_validate(
        {
            "request_id": uuid4(),
            "expected_revision": 0,
            "action": {"kind": kind, "unit_id": "sub-1", "path": []},
        }
    )
    assert request.action.kind == kind
    assert kind in Capabilities().supported_actions
    assert expected_feature in Capabilities().supported_features
    assert expected_feature not in Capabilities().unsupported_features


def test_close_has_no_expected_revision() -> None:
    assert CloseMatchRequest(request_id=uuid4())
    with pytest.raises(ValidationError):
        CloseMatchRequest.model_validate({"request_id": uuid4(), "expected_revision": 0})


def test_invitation_and_join_secrets_are_not_serialized() -> None:
    secret = "s" * 43
    issue = IssueInvitationRequest(request_id=uuid4(), invitation_token=secret)
    join = JoinSlotRequest(request_id=uuid4(), invitation_token=secret, display_name="  Player  ")
    assert issue.expires_in_seconds == 900
    assert join.display_name == "Player"
    for model in (issue, join):
        assert secret not in repr(model)
        assert "invitation_token" not in model.model_dump()
        assert secret not in model.model_dump_json()
        assert model.invitation_token.get_secret_value() == secret
    for seconds in (59, 3601, True):
        with pytest.raises(ValidationError):
            IssueInvitationRequest(
                request_id=uuid4(), invitation_token=secret, expires_in_seconds=seconds
            )
    for name in ("  ", "x" * 81):
        with pytest.raises(ValidationError):
            JoinSlotRequest(request_id=uuid4(), invitation_token=secret, display_name=name)


def test_invalid_secrets_and_extra_keys_are_redacted() -> None:
    sentinel = "SECRET_DO_NOT_EXPOSE"
    for data in (
        {"invitation_token": sentinel},
        {"invitation_token": "s" * 43, sentinel: sentinel},
    ):
        request_id = uuid4()
        with pytest.raises(ValidationError) as caught:
            IssueInvitationRequest.model_validate({"request_id": request_id, **data})
        # Pydantic still prints arbitrary extra-field names in raw exceptions.
        # Adapters must use the safe conversion rather than log/return those errors.
        result = validation_error(caught.value, request_id=request_id)
        assert sentinel not in result.response.model_dump_json()
        assert result.response.request_id == request_id
        assert result.status_code == 422


def test_typed_principals_and_revoked_slot() -> None:
    player = PlayerPrincipal(
        match_id=uuid4(), player_slot=PlayerSlot.SLOT_1, authorization_generation=3
    )
    assert TypeAdapter(Principal).validate_json(player.model_dump_json()) == player
    revoked = SlotAuthorization(
        match_id=player.match_id,
        player_slot=player.player_slot,
        status=SlotStatus.REVOKED,
        authorization_generation=4,
    )
    assert revoked.model_dump(mode="json")["status"] == "revoked"
    with pytest.raises(ValidationError):
        SlotAuthorization.model_validate(dict(revoked.model_dump(), display_name="old player"))


def test_summary_and_join_response_never_return_credentials() -> None:
    old = summary()
    old = old.model_copy(
        update={
            "slots": (
                PlayerSlotState(
                    slot=PlayerSlot.SLOT_1, status=SlotStatus.JOINED, display_name="Player"
                ),
                old.slots[1],
            )
        }
    )
    converted = summary_from_controller(old)
    joined = JoinSlotResponse(match=converted, player_slot=PlayerSlot.SLOT_1)
    assert "credential" not in joined.model_dump_json()
    assert converted.configuration == VERIFIED_CONFIGURATION
    with pytest.raises(ValidationError):
        JoinSlotResponse(match=converted, player_slot=PlayerSlot.SLOT_2)
    with pytest.raises(ValidationError):
        type(converted).model_validate(dict(converted.model_dump(), slots=[]))
    assert StateResponse(summary=converted, settled=True, observation=None)
    with pytest.raises(ValidationError):
        StateResponse(summary=converted, settled=False, observation=None)


def test_capabilities_do_not_claim_runtime_actions_by_default() -> None:
    unavailable = FeatureAvailability(
        name="events",
        implemented=False,
        available=False,
        verification="unverified",
        unavailable_reason="Not wired",
    )
    caps = CapabilitiesResponse(http_sse=unavailable, mcp_subscriptions=unavailable)
    assert caps.actions == ()
    assert caps.unsupported_features == Capabilities().unsupported_features
    assert "gameplay_actions_outside_advertised_action_allowlist" in caps.unsupported_features
    assert "rule_values_or_combinations_outside_advertised_options" in caps.unsupported_features
    assert caps.supported_game_contract_versions == (1,)
    assert caps.supported_match_observation_schema_versions == (1,)
    assert caps.supported_game_state_schema_versions == (5,)
    assert not caps.mcp_resources.implemented
    assert not caps.mcp_resources.available
    assert not caps.mcp_subscriptions.available
    assert caps.mcp_compatibility.endpoint == "/mcp"
    assert caps.configuration_profiles[0].configuration == VERIFIED_CONFIGURATION
    for field in ("supported_player_counts", "supported_control_modes"):
        with pytest.raises(ValidationError):
            CapabilitiesResponse.model_validate(dict(caps.model_dump(), **{field: []}))
    with pytest.raises(ValidationError):
        CapabilitiesResponse.model_validate(
            dict(
                caps.model_dump(),
                supported_player_counts=[caps.model_dump()["supported_player_counts"][0]] * 2,
            )
        )
    with pytest.raises(ValidationError):
        CapabilitiesResponse.model_validate(dict(caps.model_dump(), supported_control_modes=["ai"]))
    assert caps.supported_control_modes == ("external", "computer")
    with pytest.raises(ValidationError):
        FeatureAvailability(
            name="events", implemented=False, available=True, verification="unverified"
        )


@pytest.mark.parametrize("field", ["players", "rules"])
def test_capabilities_cannot_advertise_unverified_configuration_options(field: str) -> None:
    options = ConfigurationOptions().model_dump(mode="json")
    if field == "players":
        options[field][0]["color"] = "green"
    else:
        options[field]["fog"] = True
    with pytest.raises(ValidationError, match="Only verified"):
        ConfigurationOptions.model_validate(options)


def test_rule_options_advertise_supported_selector_values() -> None:
    options = RuleOptions()
    assert options.income_per_property == tuple(range(1000, 9501, 500))
    assert options.day_limit == (None, *range(5, 100))
    assert options.capture_limit == (None, *range(12, 28))
    assert options.co_powers == (True, False)
    assert options.weather == ("clear", "rain", "snow", "random")
    assert options.fog == (False, True)
    assert (options.initial_funds.minimum, options.initial_funds.maximum) == (0, 9_999_990)
    assert options.initial_funds.step == 10
    assert options.initial_funds.slots == tuple(PlayerSlot)


def initial_funds_configuration(map_id: str, grant: dict) -> MatchConfiguration:
    count = {"bean_island": 2, "poem_cape": 3, "coil_range": 4}[map_id]
    return MatchConfiguration(
        map_id=map_id,
        players=default_players(count),
        rules=RuleConfiguration.model_validate(dict(profile()["rules"], initial_funds=grant)),
    )


@pytest.mark.parametrize(
    ("map_id", "grant"),
    [
        ("bean_island", {"amount": 5000, "slots": ["slot_1"]}),
        ("bean_island", {"amount": 10000, "slots": ["slot_1", "slot_2"]}),
        ("bean_island", {"amount": 0, "slots": ["slot_2"]}),
        ("poem_cape", {"amount": 3000, "slots": ["slot_2", "slot_3"]}),
        ("coil_range", {"amount": 9_999_990, "slots": ["slot_1", "slot_2", "slot_3", "slot_4"]}),
    ],
)
def test_initial_funds_grants_round_trip_through_controller(map_id: str, grant: dict) -> None:
    configuration = initial_funds_configuration(map_id, grant)
    expected = InitialFundsGrant.model_validate(grant)
    assert configuration.rules.initial_funds == expected
    assert MatchConfiguration.model_validate_json(configuration.model_dump_json()) == configuration
    durable = configuration_to_controller(configuration)
    assert durable.rules.initial_funds == expected
    assert configuration_from_controller(durable) == configuration
    assert "configurable_initial_funds_grants" in Capabilities().supported_features


@pytest.mark.parametrize(
    "amount", [-10, -1, 5, 999, 9_999_995, 10_000_000, True, False, "5000", 5000.0, None]
)
def test_malformed_initial_funds_amounts_are_invalid(amount: object) -> None:
    with pytest.raises(ValidationError):
        InitialFundsGrant.model_validate({"amount": amount, "slots": ["slot_1"]})


@pytest.mark.parametrize(
    "slots", [[], ["slot_1", "slot_1"], ["slot_0"], ["slot_5"], "slot_1", None, [1], [True]]
)
def test_malformed_initial_funds_slots_are_invalid(slots: object) -> None:
    with pytest.raises(ValidationError):
        InitialFundsGrant.model_validate({"amount": 100, "slots": slots})


def test_initial_funds_slots_must_be_a_subset_of_the_configured_players() -> None:
    configuration = initial_funds_configuration(
        "bean_island", {"amount": 1000, "slots": ["slot_1", "slot_3"]}
    )
    with pytest.raises(ContractValidationError) as caught:
        validate_configuration(configuration)
    assert caught.value.body.code is ErrorCode.INVALID_REQUEST
    assert caught.value.body.details["field"] == "configuration.rules.initial_funds.slots"


def test_initial_funds_error_paths_use_safe_field_names() -> None:
    with pytest.raises(ValidationError) as caught:
        RuleConfiguration.model_validate(
            dict(profile()["rules"], initial_funds={"amount": 5, "slots": []})
        )
    error = validation_error(caught.value)
    assert error.response.error.details["field_1"] == "initial_funds.amount"


def test_omitted_initial_funds_defaults_to_the_income_behavior() -> None:
    rules = profile()["rules"]
    assert rules["initial_funds"] is None
    assert VERIFIED_CONFIGURATION.rules.initial_funds is None
    stored = FixedMatchConfiguration().model_dump(mode="json")
    # Persisted documents written before the grant existed never carry the field.
    del stored["rules"]["initial_funds"]
    legacy = FixedMatchConfiguration.model_validate_json(json.dumps(stored))
    assert legacy.rules.initial_funds is None
    assert configuration_from_controller(legacy).rules.initial_funds is None
    del rules["initial_funds"]
    assert (
        MatchConfiguration.model_validate(dict(profile(), rules=rules)).rules.initial_funds is None
    )


def test_fog_configuration_round_trips_and_observations_are_omniscient() -> None:
    data = profile()
    data["rules"]["fog"] = True
    configuration = MatchConfiguration.model_validate(data)
    assert validate_configuration(configuration) == configuration
    durable = configuration_to_controller(configuration)
    assert durable.rules.fog is True
    assert configuration_from_controller(durable).rules.fog is True
    assert (
        CapabilitiesResponse.model_fields["observation_visibility"].default
        == "omniscient_trusted_clients"
    )
    assert "fog_enabled_matches" in Capabilities().supported_features
    assert "omniscient_trusted_client_observations" in Capabilities().supported_features
    assert "fog_of_war" not in Capabilities().unsupported_features


@pytest.mark.parametrize("income", [0, 999, 1250, 9750, 10000, True, "2000"])
def test_unsupported_income_values_are_invalid(income: object) -> None:
    with pytest.raises(ValidationError):
        RuleConfiguration.model_validate(dict(profile()["rules"], income_per_property=income))


def test_co_selection_round_trips_into_durable_configuration() -> None:
    players = list(VERIFIED_CONFIGURATION.players)
    players[0] = players[0].model_copy(update={"co_id": "sami"})
    players[1] = players[1].model_copy(update={"co_id": "nell"})
    selected = VERIFIED_CONFIGURATION.model_copy(update={"players": tuple(players)})
    durable = configuration_to_controller(selected)
    assert durable.player_1_co == "sami"
    assert durable.player_2_co == "nell"
    assert configuration_from_controller(durable) == selected


def test_state_response_preserves_boundary_identity_and_revision(memory) -> None:
    current = summary_from_controller(summary())
    observation = MatchObservationTracker(current.match_id).commit_boundary(decode(memory))
    current = current.model_copy(
        update={"revision": observation.revision, "lifecycle": MatchLifecycle.PLAYABLE}
    )
    state = StateResponse(summary=current, settled=True, observation=observation)
    assert StateResponse.model_validate_json(state.model_dump_json()) == state
    for changed in (
        replace(observation, match_id=uuid4()),
        replace(observation, revision=observation.revision + 1),
    ):
        with pytest.raises(ValidationError):
            StateResponse(summary=current, settled=True, observation=changed)


@pytest.mark.parametrize("code", list(ErrorCode))
def test_every_error_has_a_stable_status(code: ErrorCode) -> None:
    assert set(ERROR_HTTP_STATUS) == set(ErrorCode)
    result = map_error(ErrorBody(code=code, message="Safe service failure"))
    assert result.status_code == ERROR_HTTP_STATUS[code]
    assert result.headers["Cache-Control"] == "no-store"
    if code is ErrorCode.INVALID_CREDENTIAL:
        assert result.headers["WWW-Authenticate"] == "Bearer"
    if code is ErrorCode.COMMAND_CAPACITY:
        assert result.headers["Retry-After"] == "1"


@pytest.mark.parametrize("status", [400, 413, 415, 422])
def test_invalid_request_context_status(status: int) -> None:
    assert (
        map_error(
            ErrorBody(code=ErrorCode.INVALID_REQUEST, message="Invalid request"),
            request_failure_status=status,
        ).status_code
        == status
    )
    assert internal_error().response.error.message == "Internal server error"


def test_debug_bounds_before_queueing() -> None:
    common = {"request_id": uuid4(), "expected_revision": 0}
    assert DebugButtonsRequest(**common, frames=1, buttons=("a", "b"))
    for buttons in (("neutral", "a"), ("a", "a"), ()):
        with pytest.raises(ValidationError):
            DebugButtonsRequest(**common, frames=1, buttons=buttons)
    with pytest.raises(ValidationError):
        DebugButtonsRequest(**common, frames=601, buttons=("a",))
    assert DebugMemoryWriteRequest(**common, address=0, data=base64.b64encode(b"x" * 256).decode())
    for data in ("!!!!", "eA==\n", base64.b64encode(b"x" * 257).decode()):
        with pytest.raises(ValidationError):
            DebugMemoryWriteRequest(**common, address=0, data=data)
    with pytest.raises(ValidationError):
        DebugMemoryReadRequest(expected_revision=0, address=0xFFFFFFFF, length=2)


def test_income_option_is_not_mislabeled_as_starting_cash() -> None:
    configuration = configuration_from_controller(FixedMatchConfiguration())
    rules = configuration.model_dump(mode="json")["rules"]
    assert rules["income_per_property"] == 1000
    assert "starting_funds" not in rules
    rules["starting_funds"] = rules.pop("income_per_property")
    with pytest.raises(ValidationError):
        MatchConfiguration.model_validate(dict(configuration.model_dump(mode="json"), rules=rules))
