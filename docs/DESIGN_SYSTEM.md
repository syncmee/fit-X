# fiT-X design system

[Screen gallery](../README.md) · [Architecture](PROJECT_ARCHITECTURE.md)

Design the interaction at 360–430px first. The most frequent action on Today is logging a meal. Keep the meal button visible even when a workout is scheduled. Show the current value and its unit beside each target.

## Shared styles

[Entry styles](../templates/_entry_styles.html) define the tokens and form controls used across Login, Onboarding, Dashboard and Admin. [Tailwind input](../tailwind.input.css) sets touch, focus, text and motion defaults under `.fitx-app`. Use [Dashboard CSS](../static/css/dashboard.css) and [Admin styles](../templates/admin/_styles.html) for screen-specific layout.

| Token | Value | Use |
| --- | --- | --- |
| `--bg` | `#0A0A0A` | Page background |
| `--surface` | `#121212` | Cards and fields |
| `--raised` | `#191D1B` | Sheets, menus and floating controls |
| `--text` | `#F5F5F5` | Primary text |
| `--muted` | `#9CA3AF` | Captions, units and secondary data |
| `--outline` | `#718079` | Input boundaries |
| `--green` | `#4ADE80` | Main action, selection and focus |
| `--coach` | `#2CC470` | Raised Coach button |
| `--yellow` | `#FEF08A` | Streak and secondary chart series |
| `--error` | `#FF8585` | Validation and destructive actions |

Use Inter for headings, copy and controls. Use JetBrains Mono for compact data labels. Start at 28px for screen titles, 20px for sections, 16px for body and form text, and 14px for secondary copy. Prefer tabular numerals for changing totals.

- **Spacing** follows a 4px grid. Start with 16px page gutters, 12px between related actions and 20–24px between sections.
- **Shape** uses 12px corners for fields and buttons, 16px for panels and rounded top corners for bottom sheets.
- **Touch** requires a 44px minimum hit area. Primary buttons are at least 48px high and shared text fields are at least 52px high.
- **Feedback** pairs colour with a label, icon or state. Keep keyboard focus visible and use inline text for errors the user can correct.

## Navigation and input

The floating dock contains Home, Meals, Coach, Train and Stats. Coach sits above the dock centre. Quests are available from Streak. The desktop layout moves navigation to a sidebar.

The Settings sheet has a fixed header and five tabs. The content below them scrolls independently. Only administrators see the Admin link. On phones the Admin overview provides direct section links, and records stack into labelled rows.

Use `--header-clearance` for controls near the iPhone status bar. It includes the top safe area and clearance for the system blur. Use `env(safe-area-inset-bottom)` for the dock and bottom sheets. [Dashboard actions](../static/dashboard-actions.js) tracks the visual viewport so overlays can resize when the keyboard opens.

## Motion and launch

Keep press feedback short. Show pending requests on the affected control and allow the user to continue writing while Coach works. Honour `prefers-reduced-motion`.

The [launch artwork](../templates/_launch_art.html) uses the runner and wordmark in [static/branding](../static/branding). The runner lights up, moves forward with a short trail and reveals the wordmark. The overlay fades by 900ms. A tap or key press dismisses it immediately. The [iOS startup images](../static/splash/v2) are separate from this in-app animation.

The [public landing page](../templates/homepage.html) uses its own marketing treatments, including translucent panels, alternating background bands and scroll reveals. Keep those effects separate from daily logging and account forms.

## Review checklist

- Check 360, 390 and 430px widths, then verify desktop navigation.
- Open Settings with and without Admin access. Scroll the form and confirm the close button stays reachable.
- Test a cold installed launch, a warm resume and reduced motion. Check the notch and software keyboard on a physical phone.
- Review empty, pending, offline, success and failure states with sample data. Check contrast and keyboard operation.
- Run `npm run build:css` after changing Tailwind classes and include the generated stylesheet in the commit.
