"""Stylesheet and theme choice for the native Streamlit components.

Three voices stay apart without relying on color. Stored mail sits on a sheet. The
analyst writes in one bordered panel. Values the software derived are small and
labelled on the desk around them. Marker yellow is reserved for quoted words that a
person marked. Colors and fonts come from ``mailarium.platform.design``.
"""
# ruff: noqa: E501 -- CSS selectors stay readable as rendered contracts.

from __future__ import annotations

import streamlit as st

from mailarium.platform.design import FONT, FONT_MONO, css_tokens

_CSS = """
<style>
:root {
    __TOKENS__
    --font:__FONT__;
    --mono:__MONO__;
    --t-xs:.8125rem; --t-sm:.875rem; --t-md:1rem; --t-lg:1.125rem; --t-xl:1.375rem; --t-2xl:1.75rem; --t-3xl:2.375rem;
    --s-1:.25rem; --s-2:.5rem; --s-3:.75rem; --s-4:1rem; --s-5:1.5rem; --s-6:2rem; --s-7:3rem;
    --gutter:2.5rem; --measure:42rem; --radius:6px; --quick:120ms ease-out;
}

/* Ground */
html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] { background:var(--desk); color:var(--ink); font-family:var(--font); }
.stApp { font-size:16px; }
[data-testid="stHeader"] { background:transparent; height:0; pointer-events:none; }
[data-testid="stToolbar"], [data-testid="stDecoration"], [data-testid="stStatusWidget"] { display:none; }
.block-container, [data-testid="stMainBlockContainer"] { max-width:100%; padding:0 var(--gutter) var(--s-6); }
[data-testid="stVerticalBlock"] { gap:var(--s-4); }
[data-testid="stElementContainer"]:has(style) { display:none; }
/* Streamlit pulls the next element up by the bottom margin of a paragraph; custom markup has no such margin. */
[data-testid="stMarkdownContainer"]:not(:has(> :is(p, ul, ol):last-child)) { margin-bottom:0 !important; }
[data-testid="stMarkdownContainer"] p, [data-testid="stMarkdownContainer"] li, [data-testid="stText"], [data-testid="stCheckbox"] p { color:var(--ink); }
.mobile-skip { display:none; }
::selection { background:var(--action); color:var(--action-ink); }

/* Type */
h1, h2, h3, h4 { color:var(--ink) !important; font-family:var(--font) !important; font-weight:600 !important; letter-spacing:-.012em; text-wrap:balance; }
h1 { font-size:var(--t-2xl) !important; line-height:1.2 !important; padding:0 !important; }
h2 { font-size:var(--t-xl) !important; line-height:1.3 !important; padding:0 !important; }
h3 { font-size:var(--t-lg) !important; line-height:1.35 !important; padding:0 !important; }
h4 { font-size:var(--t-md) !important; padding:0 !important; }
[data-testid="stHeadingWithActionElements"] a, [data-testid="stHeaderActionElements"] { display:none !important; }
p, li, label, input, textarea, button, summary, td, th { font-family:var(--font) !important; }
p, li { line-height:1.55; }
code, pre, kbd { font-family:var(--mono) !important; }
[data-testid="stCaptionContainer"] { opacity:1 !important; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p, .page-note { color:var(--ink-2) !important; font-size:var(--t-sm) !important; }
a, [data-testid="stMarkdownContainer"] a { color:var(--action); text-underline-offset:.2em; }
a:hover, [data-testid="stMarkdownContainer"] a:hover { color:var(--action-hover); }
.label { display:block; font-size:var(--t-xs); font-weight:500; line-height:1.4; color:var(--ink-2); }
.num { font-variant-numeric:lining-nums tabular-nums; }
.identifier { font-family:var(--mono); font-size:.92em; overflow-wrap:anywhere; }

/* Quotes: yellow only where the words are in the stored message */
.marked { background:var(--marker); color:var(--marker-ink); padding:.08em 0; box-shadow:inset 0 -2px var(--marker-ink); box-decoration-break:clone; -webkit-box-decoration-break:clone; }
.not-marked { text-decoration:underline dashed var(--warn) 2px; text-underline-offset:.28em; text-decoration-skip-ink:none; }

/* Shell */
.st-key-shell-header, .st-key-shell-footer {
    width:calc(100% + 2 * var(--gutter)) !important; max-width:none !important;
    margin-left:calc(-1 * var(--gutter)); margin-right:calc(-1 * var(--gutter)); padding:0 var(--gutter);
}
.st-key-shell-header { border-bottom:1px solid var(--line); }
.st-key-shell-header [data-testid="stHorizontalBlock"] { flex-wrap:nowrap; align-items:center; gap:0 var(--s-6); min-height:4rem; }
.st-key-shell-header [data-testid="stColumn"] { flex:0 0 auto !important; width:auto !important; min-width:0 !important; }
.st-key-shell-header [data-testid="stColumn"]:nth-child(2) { flex:1 1 0 !important; }
.st-key-shell-header [data-testid="stVerticalBlock"], .st-key-shell-header [data-testid="stElementContainer"], .st-key-shell-header [data-testid="stPopover"] { width:auto !important; }
.brand { display:flex; align-items:center; color:var(--ink); }
.wordmark { height:1.75rem; width:auto; display:block; }
.archive-status { font-size:var(--t-sm); color:var(--ink-2); text-align:right; white-space:nowrap; }
.archive-status .num { color:var(--ink); font-weight:600; }
.archive-status.is-empty { color:var(--warn); }
.st-key-shell-header [data-testid="stPopoverButton"] p { white-space:nowrap; font-size:var(--t-sm); }

.st-key-shell-navigation [data-testid="stRadioGroup"] { flex-wrap:nowrap; gap:var(--s-4); min-height:0; margin-left:calc(-1 * var(--s-1)); overflow-x:auto; scrollbar-width:none; }
.st-key-shell-navigation [data-testid="stRadioOption"] { position:relative; display:flex; margin:0; padding:0 var(--s-1); background:transparent !important; min-height:4rem; align-items:center !important; box-shadow:inset 0 -3px transparent; color:var(--ink-2); white-space:nowrap; cursor:pointer; transition:color var(--quick), box-shadow var(--quick); }
.st-key-shell-navigation [data-testid="stRadioOption"] > div { gap:0; }
.st-key-shell-navigation [data-testid="stRadioOption"] > div > div:first-child { display:none; }
.st-key-shell-navigation [data-testid="stRadioOption"] p { font-size:var(--t-md); font-weight:500; color:inherit !important; }
.st-key-shell-navigation [data-testid="stRadioOption"]:hover { color:var(--ink); box-shadow:inset 0 -3px var(--line); }
.st-key-shell-navigation [data-testid="stRadioOption"]:has(input:checked) { color:var(--ink); box-shadow:inset 0 -3px var(--action); }
.st-key-shell-navigation [data-testid="stRadioOption"]:has(input:checked) p { font-weight:600; }
.st-key-shell-navigation [data-testid="stRadioOption"]:has(input:focus-visible) { outline:2px solid var(--action); outline-offset:-2px; border-radius:var(--radius); }

.st-key-shell-footer { margin-top:var(--s-7); padding-top:var(--s-4); border-top:1px solid var(--line); }
.shell-footer { display:flex; justify-content:space-between; gap:var(--s-2) var(--s-5); flex-wrap:wrap; font-size:var(--t-sm); color:var(--ink-2); }

/* Page headings */
.page-heading { margin:var(--s-5) 0 var(--s-1); max-width:var(--measure); }
.page-heading .page-note { display:block; margin-top:var(--s-2); line-height:1.55; font-size:var(--t-md) !important; }
.page-title { margin:var(--s-5) 0 0 !important; }
.page-title.is-quiet { font-size:var(--t-xl) !important; }
p.page-note { max-width:var(--measure); font-size:var(--t-md) !important; }

/* Search */
.st-key-search-desk { margin-top:var(--s-6); }
.st-key-search-desk > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] { flex-wrap:nowrap; gap:var(--s-7); align-items:flex-start; }
.search-landing-heading { margin:0 0 var(--s-4); }
.search-landing-heading h1 { font-size:var(--t-3xl) !important; line-height:1.12 !important; letter-spacing:-.022em; margin:0 !important; }
.search-landing-heading .page-note { font-size:var(--t-lg) !important; margin-top:var(--s-3); }
.search-landing-marker, .search-compact-marker { display:none; }
[data-testid="stForm"] { border:0; padding:0; background:transparent; }
[data-testid="stForm"]:has(.search-landing-marker) input[aria-label="Question or phrase"] { font-size:var(--t-lg) !important; }
[data-testid="stForm"]:has(.search-landing-marker) [data-testid="stTextInputRootElement"]:has(input[aria-label="Question or phrase"]) { min-height:3.5rem; }
.search-help { padding-top:var(--s-2); max-width:24rem; }
.search-help h2 { font-size:var(--t-md) !important; margin:0 !important; }
.search-help dl { margin:0; }
.search-help dt { color:var(--ink); font-size:var(--t-sm); font-weight:600; margin-top:var(--s-4); }
.search-help dd { margin:var(--s-1) 0 0; color:var(--ink-2); font-size:var(--t-sm); line-height:1.5; }

/* Fields: colors come from the theme in .streamlit/config.toml; a session theme that differs needs them here too */
[data-testid="stWidgetLabel"] p { color:var(--ink); font-size:var(--t-sm); font-weight:500; }
[data-testid="stTextInputRootElement"], [data-testid="stNumberInputContainer"], [data-testid="stDateInputField"], [data-testid="stSelectbox"] [role="group"], [data-testid="stTextAreaRootElement"] { min-height:2.75rem; background:var(--field) !important; color:var(--ink) !important; border:1px solid var(--control) !important; border-radius:var(--radius) !important; }
[data-testid="stTextInputRootElement"]:focus-within, [data-testid="stNumberInputContainer"]:focus-within, [data-testid="stDateInputField"]:focus-within, [data-testid="stSelectbox"] [role="group"]:focus-within, [data-testid="stTextAreaRootElement"]:focus-within { border-color:var(--action) !important; box-shadow:0 0 0 2px var(--action) !important; }
[data-testid="stTextInputRootElement"] input, [data-testid="stNumberInputContainer"] input, [data-testid="stSelectbox"] input, textarea { background:transparent !important; color:var(--ink) !important; caret-color:var(--ink); font-size:var(--t-md) !important; }
input::placeholder, textarea::placeholder { color:var(--ink-2) !important; opacity:1; }
[data-testid="stNumberInputContainer"] button, [data-testid="stSelectbox"] button, [data-testid="stDateInputField"] button { background:transparent !important; color:var(--ink-2) !important; }
[data-testid="stDateInputField"] [role="spinbutton"], [data-testid="stDateInputField"] [role="group"] { color:var(--ink) !important; }
[data-testid="stPopoverBody"], [data-testid="stSelectboxVirtualDropdown"], [data-testid="stDateInputCalendar"], [data-testid="stDateInputCalendar"] header { background:var(--field) !important; color:var(--ink) !important; }
[data-testid="stPopoverBody"] { border:1px solid var(--control) !important; border-radius:var(--radius) !important; padding:var(--s-4) !important; }
[data-testid="stSelectboxVirtualDropdown"] [role="listbox"] { background:transparent !important; }
[data-testid="stSelectboxVirtualDropdown"] [role="option"] { color:var(--ink) !important; }
[data-testid="stSelectboxVirtualDropdown"] [role="option"]:is(:hover, [data-focused="true"], [data-selected="true"]) { background:var(--hover) !important; }
[data-testid="stDateInputCalendar"] :is(h2, th, button, [role="button"]) { color:var(--ink) !important; }
[data-testid="stDateInputField"] span { color:var(--ink) !important; }
[data-testid="stTooltipIcon"] svg { color:var(--ink-2) !important; stroke:var(--ink-2) !important; }
[data-testid="stSlider"] [role="group"] > [data-orientation] > div:has(input[type="range"]) { background:var(--action) !important; }
[data-testid="stCheckbox"] label > span + div { background:var(--field) !important; border-color:var(--control) !important; }
[data-testid="stCheckbox"] label:has(input:checked) > span + div { background:var(--action) !important; border-color:var(--action) !important; }
[data-testid="stCheckbox"] label:has(input:checked) > span + div svg { color:var(--action-ink) !important; stroke:var(--action-ink); }
[data-testid="stSliderThumbValue"], [data-testid="stSliderTickBar"], [data-testid="stSliderThumbValue"] p, [data-testid="stSliderTickBar"] p { color:var(--ink-2) !important; font-variant-numeric:tabular-nums; }

/* Buttons */
.stButton button, .stDownloadButton button, .stFormSubmitButton button, [data-testid="stPopoverButton"] {
    background:transparent; border:1px solid var(--control); border-radius:var(--radius); color:var(--ink);
    min-height:2.75rem; padding:var(--s-2) var(--s-4); box-shadow:none; transition:background-color var(--quick), border-color var(--quick);
}
.stButton button p, .stDownloadButton button p, .stFormSubmitButton button p { font-size:var(--t-md); font-weight:500; }
button[kind^="primary"], .stFormSubmitButton button[kind^="primary"], .stDownloadButton button[kind^="primary"] { background:var(--action); border-color:var(--action); color:var(--action-ink); }
button[kind^="primary"] p { color:var(--action-ink); }
button[kind^="primary"]:hover { background:var(--action-hover); border-color:var(--action-hover); color:var(--action-ink); }
button[kind^="secondary"]:hover, [data-testid="stPopoverButton"]:hover { border-color:var(--ink-2); color:var(--ink); background:var(--hover); }
button:disabled, button:disabled:hover { opacity:1; background:transparent !important; border-color:var(--line) !important; color:var(--ink-2) !important; cursor:not-allowed; }
button:disabled p { color:var(--ink-2) !important; }
button:focus-visible, summary:focus-visible, a:focus-visible, [tabindex]:not(section):not(input):not(textarea):focus-visible { outline:2px solid var(--action) !important; outline-offset:2px !important; box-shadow:none !important; }
.stButton button[kind="tertiary"] { border:0; background:transparent; padding:0 var(--s-1); color:var(--action); }
.stButton button[kind="tertiary"] p { color:inherit; text-decoration:underline; text-underline-offset:.25em; }
.stButton button[kind="tertiary"]:hover { color:var(--action-hover); background:transparent; }
[data-testid="stPopoverBody"] .stButton button { border-color:transparent; padding-left:var(--s-3); }
[data-testid="stPopoverBody"] .stButton button, [data-testid="stPopoverBody"] .stButton button > div { justify-content:flex-start; width:100%; }
[data-testid="stPopoverBody"] .stButton button:hover { background:var(--hover); border-color:transparent; }
[data-testid="stPopoverBody"] [data-testid="stVerticalBlock"] { gap:var(--s-2); }

/* Disclosures, alerts, code */
[data-testid="stExpander"] details { background:transparent; border:1px solid var(--line); border-radius:var(--radius); }
[data-testid="stExpander"] summary { padding:var(--s-3) var(--s-4); background:transparent !important; }
[data-testid="stExpander"] summary:hover { background:var(--hover) !important; }
[data-testid="stExpander"] summary p, [data-testid="stExpander"] summary span { color:var(--ink); font-size:var(--t-sm); font-weight:500; }
[data-testid="stExpander"] summary svg { color:var(--ink-2); fill:var(--ink-2); }
[data-testid="stAlert"] [data-testid="stAlertContainer"] { background:transparent; color:var(--ink); border:1px solid var(--control); border-radius:var(--radius); padding:var(--s-3) var(--s-4); max-width:var(--measure); }
[data-testid="stAlert"] p, [data-testid="stAlert"] li { color:var(--ink) !important; font-size:var(--t-md); }
[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) [data-testid="stAlertContainer"] { border-color:var(--warn); }
[data-testid="stAlert"]:has([data-testid="stAlertContentWarning"]) p { color:var(--warn) !important; }
[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) [data-testid="stAlertContainer"] { border-color:var(--danger); border-width:2px; }
[data-testid="stAlert"]:has([data-testid="stAlertContentError"]) p { color:var(--danger) !important; }
[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) [data-testid="stAlertContainer"] { border-color:var(--ok); }
[data-testid="stAlert"]:has([data-testid="stAlertContentSuccess"]) p { color:var(--ok) !important; }
[data-testid="stAlert"] code, [data-testid="stMarkdownContainer"] code { background:var(--hover); color:var(--ink); border-radius:3px; padding:.1em .35em; font-size:.88em; }
[data-testid="stCode"] { max-width:48rem; }
[data-testid="stCode"] pre, .stCode pre { background:var(--field) !important; border:1px solid var(--line); border-radius:var(--radius); }
[data-testid="stCode"] code { background:transparent; color:var(--ink) !important; }
[data-testid="stJson"] { background:var(--field); border:1px solid var(--line); border-radius:var(--radius); padding:var(--s-3); font-size:var(--t-xs); }
[data-testid="stDataFrame"] { filter:__GRID_FILTER__; }
[data-testid="stSpinner"], [data-testid="stSpinner"] p { color:var(--ink-2); font-size:var(--t-sm); }
hr { border-color:var(--line) !important; margin:var(--s-4) 0 !important; }

/* What was searched and how: stated by the software */
.result-summary { display:flex; align-items:baseline; flex-wrap:wrap; gap:var(--s-1) var(--s-4); color:var(--ink-2); font-size:var(--t-sm); }
.result-summary strong { font-weight:600; color:var(--ink); }
.result-context, .search-control-chips { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-4); }
.result-context span, .search-control-chips span { font-size:var(--t-sm); color:var(--ink-2); overflow-wrap:anywhere; }
.capture-context { display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--s-1) var(--s-3); }
.search-control-chips span:first-child { color:var(--ink); }

/* Candidates beside the sheet */
.mailarium-results-marker, .mailarium-document-marker { display:none; }
[data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .mailarium-results-marker) { flex-wrap:nowrap; gap:var(--s-5); align-items:flex-start; }
[data-testid="stColumn"]:has(.mailarium-results-marker), [data-testid="stColumn"]:has(.mailarium-document-marker) { min-width:0 !important; }
[data-testid="stColumn"]:has(.mailarium-results-marker) [data-testid="stVerticalBlock"] { gap:var(--s-1); }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button { border-color:transparent; width:100%; min-height:0; padding:var(--s-3) var(--s-4); text-align:left; justify-content:flex-start; }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button > div, [data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button span, [data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button [data-testid="stMarkdownContainer"] { display:block; width:100%; text-align:left; }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button p { display:block; white-space:normal; color:var(--ink-2); font-size:var(--t-sm); font-weight:400; line-height:1.45; margin:0; text-align:left; }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button strong { font-size:var(--t-md); font-weight:600; color:var(--ink); }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button code { background:none; padding:0; margin-right:var(--s-1); font-family:var(--font) !important; font-size:var(--t-sm); font-variant-numeric:tabular-nums; color:var(--ink-2); }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button:hover { background:var(--hover); border-color:transparent; }
[data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button[kind^="primary"] { background:var(--sheet); border-color:var(--action); box-shadow:0 0 0 1px var(--action); }
[data-testid="stColumn"]:has(.mailarium-results-marker) [data-testid="stCaptionContainer"] { padding:var(--s-2) var(--s-4) 0; }
[data-testid="stColumn"]:has(.mailarium-results-marker) [data-testid="stHorizontalBlock"] .stButton button { border-color:var(--control); justify-content:center; }

/* The sheet: a stored message */
.archive-document { background:var(--sheet); border:1px solid var(--line); padding:var(--s-6); color:var(--ink); }
.archive-document header { margin-bottom:var(--s-4); }
.archive-document h2 { font-size:var(--t-2xl) !important; line-height:1.2 !important; margin:var(--s-1) 0 0 !important; max-width:var(--measure); overflow-wrap:anywhere; }
.document-metadata { display:grid; grid-template-columns:auto minmax(0,1fr); gap:var(--s-1) var(--s-4); margin:0; max-width:var(--measure); }
.document-metadata dt, .document-metadata dd { font-size:var(--t-sm); }
.document-metadata dt { color:var(--ink-2); }
.document-metadata dd { margin:0; color:var(--ink); overflow-wrap:anywhere; }
.thread-line { font-size:var(--t-sm); color:var(--ink-2); margin-top:var(--s-1); }
.document-body { font-size:1.0625rem; line-height:1.65; color:var(--ink); white-space:normal; overflow-wrap:anywhere; margin-top:var(--s-5); padding-top:var(--s-5); border-top:1px solid var(--line); max-width:var(--measure); }
.document-body .is-empty { font-size:var(--t-md); color:var(--warn); }
.quoted-history { display:block; margin:var(--s-4) 0 0; padding-left:var(--s-5); color:var(--ink-2); font-size:var(--t-md); }
.quoted-history .label { margin-bottom:var(--s-1); user-select:none; }
.document-attachments { border-top:1px solid var(--line); margin-top:var(--s-5); padding-top:var(--s-4); max-width:var(--measure); font-size:var(--t-sm); color:var(--ink-2); }
.document-attachments ul { list-style:none; margin:var(--s-1) 0 0; padding:0; }
.document-attachments li.document-attachment { display:flex; gap:var(--s-3); align-items:baseline; margin:0 !important; padding:var(--s-1) 0; overflow-wrap:anywhere; font-size:var(--t-sm); color:var(--ink); }
.document-attachment small { margin-left:auto; color:var(--ink-2); font-size:var(--t-xs); white-space:nowrap; }

/* Thread */
.thread-heading { margin-top:var(--s-4) !important; }
.thread-summary { font-size:var(--t-sm); color:var(--ink-2); }
.thread-summary .num { color:var(--ink); }
.thread-email { background:var(--sheet); border:1px solid var(--line); padding:var(--s-4) var(--s-5); margin:0 0 var(--s-2); max-width:calc(var(--measure) + 4rem); }
.thread-email.is-reply { margin-left:var(--s-5); }
.thread-email-header { display:flex; flex-wrap:wrap; gap:var(--s-1) var(--s-3); align-items:baseline; font-size:var(--t-sm); color:var(--ink-2); }
.thread-email-header strong { font-weight:600; color:var(--ink); }
.thread-email-header .label { display:inline; }
.thread-email-subject { width:100%; }
.thread-email-body .document-body { margin-top:var(--s-3); padding-top:0; border-top:0; font-size:var(--t-md); }

/* Labelled values */
.value-list { margin:0; }
.value-list dt, .value-list dd { font-size:var(--t-sm); }
.value-list > div { display:grid; grid-template-columns:10rem minmax(0,1fr); gap:var(--s-3); border-bottom:1px solid var(--line); padding:var(--s-2) 0; }
.value-list dt { color:var(--ink-2); }
.value-list dd { margin:0; color:var(--ink); overflow-wrap:anywhere; }

/* Capture: the source beside the analyst's panel */
.st-key-capture-form { border:2px solid var(--control); border-radius:var(--radius); padding:var(--s-5); }
.st-key-capture-form [data-testid="stVerticalBlock"] { gap:var(--s-3); }
.capture-heading { margin:0 !important; }
.quote-status { font-size:var(--t-sm); font-weight:600; color:var(--ok); margin:0; }
.quote-status::before { content:"✓"; margin-right:.3em; }
.quote-status.is-unmatched { color:var(--warn); }
.quote-status.is-unmatched::before { content:"✗"; margin-right:.3em; }
.quote-status.is-near::before { content:"≈"; margin-right:.3em; }

/* Facts: a few counts on one line */
.facts { display:flex; flex-wrap:wrap; gap:var(--s-2) var(--s-6); margin:var(--s-3) 0 0; }
.facts div { display:flex; align-items:baseline; gap:.4em; }
.facts dt { font-size:var(--t-md); color:var(--ink-2); }
.facts dd { margin:0; font-size:var(--t-xl); font-weight:600; color:var(--ink); font-variant-numeric:lining-nums tabular-nums; }
.facts dd.is-caution { color:var(--warn); }
[data-testid="stVegaLiteChart"] { max-width:56rem; }

/* Evidence ledger */
.evidence-entry { display:grid; grid-template-columns:9.5rem minmax(0,1fr); gap:var(--s-2) var(--s-5); padding:var(--s-5) 0; border-top:1px solid var(--line); }
.evidence-entry-register { display:flex; flex-direction:column; gap:var(--s-1); font-size:var(--t-sm); color:var(--ink-2); font-variant-numeric:tabular-nums; }
.evidence-entry-register .evidence-id { color:var(--ink); font-weight:600; font-size:var(--t-md); }
.evidence-entry-body { min-width:0; max-width:calc(var(--measure) + 4rem); }
.evidence-entry-body h3 { margin:0 !important; overflow-wrap:anywhere; }
.evidence-entry-body p { margin:var(--s-2) 0 0; overflow-wrap:anywhere; }
.evidence-entry-body p b { font-weight:600; }
.evidence-entry-body p.evidence-entry-source { font-size:var(--t-sm); color:var(--ink-2); margin:var(--s-1) 0 0; }
[data-testid="stMarkdownContainer"] blockquote.evidence-quote, .evidence-quote { background:var(--sheet); border:1px solid var(--line) !important; color:var(--ink) !important; font-size:1.0625rem; line-height:1.7; margin:var(--s-3) 0; padding:var(--s-3) var(--s-4) !important; overflow-wrap:anywhere; white-space:pre-wrap; opacity:1; }
.evidence-entry-body p.evidence-meta { color:var(--ink-2); font-size:var(--t-xs); margin-top:var(--s-3); }
.evidence-status { color:var(--ok); font-weight:600; }
.evidence-status::before { content:"✓"; margin-right:.3em; }
.evidence-status.is-unmatched { color:var(--warn); }
.evidence-status.is-unmatched::before { content:"✗"; margin-right:.3em; }
.ledger-empty { padding:var(--s-4) 0; color:var(--ink-2); max-width:var(--measure); line-height:1.55; }
.ledger-empty strong { display:block; font-weight:600; font-size:var(--t-xl); color:var(--ink); margin-bottom:var(--s-1); }
.ledger-heading, .analysis-heading { margin-top:var(--s-5) !important; }

/* Tables of derived values */
.register-table-wrap { overflow-x:auto; }
table.register-table { width:100%; border-collapse:collapse; font-size:var(--t-sm); }
.register-table th, .register-table td { border:0 !important; border-bottom:1px solid var(--line) !important; background:transparent !important; padding:var(--s-2) var(--s-4) var(--s-2) 0 !important; text-align:left; vertical-align:top; }
.register-table th { color:var(--ink-2); font-weight:500; border-bottom-color:var(--control) !important; }
.register-table td { color:var(--ink); overflow-wrap:break-word; }
.register-table .is-num { text-align:right; font-variant-numeric:lining-nums tabular-nums; white-space:nowrap; }

/* Export */
.review-note { border:1px solid var(--warn); border-radius:var(--radius); padding:var(--s-3) var(--s-4); line-height:1.5; max-width:var(--measure); }
.review-note strong { display:block; font-weight:600; color:var(--warn); }
.review-note p { margin:0; }
.export-success h2 { margin:0 !important; }
.export-success h2::before { content:"✓"; margin-right:.3em; color:var(--ok); }
.export-success p { color:var(--ink-2); margin:var(--s-1) 0 0; }
.export-finding { padding:var(--s-3) 0; }
.export-finding h3 { margin:var(--s-1) 0 0 !important; }
.export-finding h4 { font-size:var(--t-sm) !important; margin:0 !important; }
.export-finding p { margin:0; }

/* Mailbox */
.readiness { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:var(--s-4); margin:var(--s-2) 0; }
.readiness dt { font-size:var(--t-sm); color:var(--ink-2); }
.readiness dd { margin:0; font-size:var(--t-lg); font-weight:600; color:var(--ink); }
.readiness dd.is-off { color:var(--ink-2); }
.readiness dd.is-off::before { content:"○"; margin-right:.3em; }
.readiness dd.is-on::before { content:"●"; margin-right:.3em; color:var(--ok); }
.readiness dd.is-attention { color:var(--warn); }
.readiness dd.is-attention::before { content:"△"; margin-right:.3em; }
.mailbox-boundary { display:flex; gap:var(--s-3); align-items:baseline; font-size:var(--t-sm); color:var(--ink); max-width:var(--measure); }
.mailbox-boundary span { color:var(--ink-2); }

/* Analysis */
.member-list { list-style:none; margin:0; padding:0; columns:2 16rem; column-gap:var(--s-6); }
.member-list li { font-size:var(--t-sm); margin:0; padding:var(--s-1) 0; break-inside:avoid; overflow-wrap:anywhere; }

@media (max-width:1100px) {
    :root { --gutter:1.5rem; }
    .st-key-shell-header [data-testid="stHorizontalBlock"] { gap:0 var(--s-5); }
    .st-key-search-desk > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] { flex-wrap:wrap; gap:var(--s-5); }
    .st-key-search-desk > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] { flex:1 0 100% !important; }
}
@media (max-width:900px) {
    .st-key-shell-header [data-testid="stHorizontalBlock"] { flex-wrap:wrap; gap:0 var(--s-4); min-height:0; }
    .st-key-shell-header [data-testid="stColumn"]:nth-child(1) { flex:1 1 0 !important; }
    .st-key-shell-header [data-testid="stColumn"]:nth-child(4) { padding:var(--s-1) 0; }
    .st-key-shell-header [data-testid="stColumn"]:nth-child(2) { order:4; flex:1 0 100% !important; }
    .st-key-shell-navigation [data-testid="stRadioOption"] { min-height:2.75rem; }
    [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .mailarium-results-marker) { flex-wrap:wrap; }
    [data-testid="stColumn"]:has(.mailarium-results-marker), [data-testid="stColumn"]:has(.mailarium-document-marker) { flex:1 0 100% !important; width:100% !important; }
    [data-testid="stColumn"]:has(.mailarium-results-marker) .stButton button p:nth-child(3) { display:none; }
    .mobile-skip { display:inline-block; font-size:var(--t-sm); padding:var(--s-2) var(--s-4); }
}
@media (max-width:640px) {
    :root { --gutter:1rem; --t-2xl:1.5rem; --t-3xl:1.75rem; }
    .archive-status { display:none; }
    .wordmark { height:1.5rem; }
    .st-key-search-desk { margin-top:var(--s-4); }
    .page-heading, .page-title { margin-top:var(--s-3) !important; }
    .search-landing-heading .page-note { font-size:var(--t-md) !important; }
    .archive-document { padding:var(--s-4); }
    .thread-email.is-reply { margin-left:var(--s-3); }
    .st-key-capture-form { padding:var(--s-4); }
    .evidence-entry { grid-template-columns:minmax(0,1fr); }
    .evidence-entry-register { flex-direction:row; flex-wrap:wrap; gap:var(--s-1) var(--s-3); align-items:baseline; }
    .value-list > div { grid-template-columns:minmax(0,1fr); gap:0; }
    .readiness { grid-template-columns:minmax(0,1fr); gap:var(--s-3); }
}
@media (prefers-reduced-motion:reduce) {
    *, *::before, *::after { animation:none !important; transition:none !important; scroll-behavior:auto !important; }
}
</style>
"""


def system_theme() -> str:
    """Return the theme Streamlit's own components use, which follows the operating system."""
    return "dark" if getattr(st.context.theme, "type", None) == "dark" else "light"


def current_theme() -> str:
    """Return the theme chosen in this session, or the system's until one is chosen."""
    chosen = st.session_state.get("web_theme")
    return chosen if chosen in ("light", "dark") else system_theme()


def build_style_css(theme: str, *, invert_grids: bool = False) -> str:
    """Build the stylesheet for one theme.

    Data grids are drawn on a canvas in Streamlit's own theme, so they are inverted when the
    session's choice differs from it.
    """
    return (
        _CSS.replace("__TOKENS__", css_tokens(theme))
        .replace("__FONT__", FONT)
        .replace("__MONO__", FONT_MONO)
        .replace("__GRID_FILTER__", "invert(1) hue-rotate(180deg)" if invert_grids else "none")
    )


def inject_styles() -> None:
    """Style native Streamlit controls without replacing their accessible semantics."""
    theme = current_theme()
    st.markdown(build_style_css(theme, invert_grids=theme != system_theme()), unsafe_allow_html=True)
