import { useRef } from "react";
import {
  THEMES,
  type Appearance,
  type ThemeId,
  type ThemePreference,
} from "./appearance";
import {
  UI_SCALE_DEFAULT,
  UI_SCALE_MAX,
  UI_SCALE_MIN,
  UI_SCALE_STEP,
} from "./ui_scale";

export type UiSettingsProps = {
  themePreference: ThemePreference;
  onThemePreferenceChange: (preference: ThemePreference) => void;
  animateBoard: boolean;
  onAnimateBoardChange: (enabled: boolean) => void;
  uiScale: number;
  onUiScaleChange: (scale: number) => void;
};

// Presentation-only settings for the human client, in their own collapsible
// card below the match workspace, roster, and emulator reference. These
// settings never affect gameplay commands or observation schemas.
export function UiSettings({
  themePreference,
  onThemePreferenceChange,
  animateBoard,
  onAnimateBoardChange,
  uiScale,
  onUiScaleChange,
}: UiSettingsProps) {
  const scaleRef = useRef<HTMLFieldSetElement>(null);
  // The card sits at the bottom of the page, so a scale change can push the
  // controls below the fold; keep them in view after every adjustment.
  function changeScale(next: number) {
    onUiScaleChange(next);
    requestAnimationFrame(() => {
      scaleRef.current?.scrollIntoView({ block: "nearest" });
    });
  }
  return (
    <details className="card ui-settings" open>
      <summary>UI settings</summary>
      <div className="toolbar">
        {Object.keys(THEMES).length > 1 && (
          <label className="appearance-setting" htmlFor="theme">
            Theme
            <select
              id="theme"
              value={themePreference.theme}
              onChange={(event) => {
                const theme = event.currentTarget.value as ThemeId;
                onThemePreferenceChange({ ...themePreference, theme });
              }}
            >
              {Object.entries(THEMES).map(([id, definition]) => (
                <option key={id} value={id}>
                  {definition.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="appearance-setting" htmlFor="appearance">
          Appearance
          <select
            id="appearance"
            value={themePreference.appearance}
            onChange={(event) => {
              const appearance = event.currentTarget.value as Appearance;
              onThemePreferenceChange({ ...themePreference, appearance });
            }}
          >
            <option value="system">System</option>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
          </select>
        </label>
        <label className="checkbox-label">
          <input
            type="checkbox"
            checked={animateBoard}
            onChange={(event) =>
              onAnimateBoardChange(event.currentTarget.checked)
            }
          />
          Animate board artwork
        </label>
        <fieldset className="ui-scale-setting" ref={scaleRef}>
          <legend>Interface scale (50–200%)</legend>
          <div>
            <button
              type="button"
              id="ui-scale-decrease"
              aria-label="Decrease interface scale"
              disabled={uiScale <= UI_SCALE_MIN}
              onClick={() =>
                changeScale(Math.max(UI_SCALE_MIN, uiScale - UI_SCALE_STEP))
              }
            >
              −
            </button>
            <output id="ui-scale-value" aria-live="polite">
              {uiScale}%
            </output>
            <button
              type="button"
              id="ui-scale-increase"
              aria-label="Increase interface scale"
              disabled={uiScale >= UI_SCALE_MAX}
              onClick={() =>
                changeScale(Math.min(UI_SCALE_MAX, uiScale + UI_SCALE_STEP))
              }
            >
              +
            </button>
            <button
              type="button"
              id="ui-scale-reset"
              disabled={uiScale === UI_SCALE_DEFAULT}
              onClick={() => changeScale(UI_SCALE_DEFAULT)}
            >
              Reset
            </button>
          </div>
        </fieldset>
      </div>
    </details>
  );
}
