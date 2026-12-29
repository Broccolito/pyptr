"""Writes the figures of the documentation: `python dev/figures.py`.

A figure here is its size and its hand-written drawing; the style, the arrow head and the background are shared.
"""

from __future__ import annotations

from html import escape
from pathlib import Path
from typing import NamedTuple

FOLDER = Path(__file__).parent.parent / "docs" / "assets" / "figures"
SCALE = 1.8  # shown pixels per unit

HEAD = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x} 0 {width} {height}" width="{shown_width:g}" height="{shown_height:g}" id="dark">
<title>{title}</title>
<desc>{alt}</desc>
<style>
svg{{--ink:#1c1e22;--bg:#fff;--s1:#d9a53a;--s2:#4f81b6}}
:target{{--ink:#efede7;--bg:#1c1e22;--s1:#e0b04a;--s2:#6a9bd0}}
.bg{{fill:var(--bg)}}
.ln,.dash{{fill:none;stroke:var(--ink);stroke-width:1;stroke-linecap:round;stroke-linejoin:round}}
.dash{{stroke-dasharray:3 2.5}}
.dot{{fill:var(--ink)}}
.s1{{fill:var(--s1)}}
.s2{{fill:var(--s2)}}
text{{fill:var(--ink);font:500 8px "IBM Plex Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace}}
.t{{font:600 8.5px system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}}
.n{{fill-opacity:.75;font:7.5px system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}}
[pathLength]{{stroke-dasharray:1}}
.a1,.a2,.a3,.a4,.a5,.a6,.a7{{animation:d .5s 1s linear both}}
.a2{{animation-delay:1.5s}}.a3{{animation-delay:2s}}.a4{{animation-delay:2.5s}}
.a5{{animation-delay:3s}}.a6{{animation-delay:3.5s}}.a7{{animation-delay:4s}}
:is(.a1,.a2,.a3,.a4,.a5,.a6,.a7)[marker-end]{{animation-name:d,m}}
@keyframes d{{1%{{opacity:0;stroke-dashoffset:1}}}}
@keyframes m{{1%,99%{{marker-end:none}}}}
@media (prefers-reduced-motion:reduce){{*{{animation:none!important}}}}
</style>
<defs><marker id="h" viewBox="0 0 6 6" refX="5" refY="3" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path class="ln" d="M1.5 1 5 3 1.5 5"/></marker></defs>
<rect class="bg" x="{x}" width="{width}" height="{height}"/>"""


class Figure(NamedTuple):
    width: int
    height: int
    title: str
    alt: str
    caption: str
    drawing: str
    x: int = 0  # left edge of the view box


FIGURES = {
    "point-live": Figure(
        240,
        108,
        "Live objects",
        "Two calls on one session: the first creates fit from cars, the second creates res from fit, and all three "
        "objects stay in the Python session.",
        "Both calls work on the objects in your Python session, and what they create stays there.",
        """
<rect class="ln" x="0.5" y="30.5" width="239" height="77" rx="3"/>
<text class="n" x="232" y="101" text-anchor="end">your Python session</text>
<text x="10" y="51">cars</text>
<circle class="dot" cx="50" cy="48" r="2"/>
<path class="ln" d="M50 48H230"/>
<g class="a1"><rect class="s2" x="40" y="5" width="5" height="8"/><text x="49" y="12">s = peter("fit")</text></g>
<path class="ln a1" pathLength="1" d="M78 17V28" marker-end="url(#h)"/>
<path class="ln a2" pathLength="1" d="M78 51V64.5" marker-end="url(#h)"/>
<g class="a3"><text x="10" y="71">fit</text><circle class="dot" cx="78" cy="68" r="2"/></g>
<path class="ln a3" pathLength="1" d="M78 68H230"/>
<g class="a4"><rect class="s2" x="143" y="5" width="5" height="8"/><text x="152" y="12">s("residuals")</text></g>
<path class="ln a4" pathLength="1" d="M172 17V28" marker-end="url(#h)"/>
<path class="ln a5" pathLength="1" d="M172 71V84.5" marker-end="url(#h)"/>
<g class="a6"><text x="10" y="91">res</text><circle class="dot" cx="172" cy="88" r="2"/></g>
<path class="ln a6" pathLength="1" d="M172 88H230"/>""",
    ),
    "point-agents": Figure(
        240,
        108,
        "System 1 and System 2",
        "A prompt goes to a System 2 agent, which calls tools and returns a Session; three inputs go to a System 1 "
        "decision model, which returns True, False and True with the probabilities 0.97, 0.08 and 0.93.",
        "An agent works with tools and returns a session. A decision model returns one Python value per input, each "
        "with its probability of yes.",
        """
<text class="n" x="0" y="37">prompt</text>
<path class="ln a1" pathLength="1" d="M30 34H71" marker-end="url(#h)"/>
<rect class="s2" x="75" y="18" width="22" height="32"/>
<path class="ln a2" pathLength="1" d="M80 16C80 2 92 2 92 13" marker-end="url(#h)"/>
<text class="n a2" x="99" y="11">tools</text>
<path class="ln a3" pathLength="1" d="M101 34H142" marker-end="url(#h)"/>
<text class="a3" x="147" y="37">Session</text>
<text class="n a3" x="147" y="48">text, value, usage</text>
<text class="n" x="86" y="61" text-anchor="middle">System 2 agent</text>
<text x="0" y="87">[a, b, c]</text>
<path class="ln a4" pathLength="1" d="M50 84H79" marker-end="url(#h)"/>
<rect class="s1" x="83.5" y="76" width="5" height="16"/>
<path class="ln a5" pathLength="1" d="M93 84H142" marker-end="url(#h)"/>
<g class="a5"><text x="147" y="87">True</text><text class="n" x="147" y="98">p=0.97</text></g>
<g class="a6"><text x="179" y="87">False</text><text class="n" x="179" y="98">p=0.08</text></g>
<g class="a7"><text x="211" y="87">True</text><text class="n" x="211" y="98">p=0.93</text></g>
<text class="n" x="86" y="103" text-anchor="middle">System 1 decision</text>""",
    ),
    "point-record": Figure(
        240,
        108,
        "Replayable sessions",
        "The prompt of a peter() call and the Python code the model returns become cells of the notebook "
        "analysis.ipynb; a later replay runs that code in a Python session with no model call.",
        "A call is recorded as notebook cells: its prompt and the Python code that ran. Replay runs the code again "
        "without a model.",
        """
<text x="0" y="14">peter("fit mpg")</text>
<rect class="s2" x="206" y="4" width="22" height="32"/>
<text class="n" x="217" y="46" text-anchor="middle">model</text>
<path class="ln a1" pathLength="1" d="M82 11H201" marker-end="url(#h)"/>
<text class="n a1" x="168" y="7" text-anchor="middle">prompt</text>
<rect class="ln" x="0.5" y="22.5" width="132" height="50" rx="3"/>
<text class="t" x="8" y="35">analysis.ipynb</text>
<g class="a2"><path class="ln" d="M9 41.5V51.5"/><text class="n" x="15" y="49">fit mpg</text></g>
<path class="ln a2" pathLength="1" d="M201 31H137" marker-end="url(#h)"/>
<text class="n a2" x="168" y="41" text-anchor="middle">Python code</text>
<g class="a3"><path class="ln" d="M9 56.5V66.5"/><text x="15" y="64">fit = smf.ols(...)</text></g>
<path class="ln a4" pathLength="1" d="M40 75V85" marker-end="url(#h)"/>
<text class="a4" x="46" y="83">pyptr.replay(...)</text>
<g class="a5"><rect class="ln" x="0.5" y="87.5" width="132" height="20" rx="3"/><text class="t" x="8" y="100.5">Python session</text><text x="100" y="100.5">fit</text></g>
<g class="a6"><rect class="dash" x="206.5" y="72.5" width="21" height="31"/><text class="n" x="200" y="91" text-anchor="end">no model call</text></g>""",
    ),
    "point-coach": Figure(
        240,
        108,
        "Recursive self-improvement",
        "A harness of note, skills, review and rules runs your task; coaches write new coaching; code checks a final "
        "run with it, the revised harness is kept only if that run passes, and the next round starts from it.",
        "Coaches revise the harness on your task. Code, not a model, decides whether the revision is kept.",
        """
<rect class="ln" x="0.5" y="6.5" width="62" height="80" rx="3"/>
<text class="t" x="8" y="20">harness</text>
<text x="15" y="36">note</text>
<text x="15" y="49">skills</text>
<text x="15" y="62">review</text>
<text x="15" y="75">rules</text>
<path class="ln a1" pathLength="1" d="M66 22H147" marker-end="url(#h)"/>
<text class="n a1" x="106" y="17" text-anchor="middle">runs of your task</text>
<rect class="s2" x="152" y="14" width="11" height="16"/>
<rect class="s2" x="167" y="14" width="11" height="16"/>
<text class="n" x="183" y="25">coaches</text>
<path class="ln a2" pathLength="1" d="M165 35V68H136" marker-end="url(#h)"/>
<text class="n a2" x="171" y="55">new coaching</text>
<rect class="dot a3" x="128" y="59" width="2" height="18"/>
<text class="n a3" x="129" y="91" text-anchor="middle">final run,</text>
<text class="n a3" x="129" y="101" text-anchor="middle">checked by code</text>
<path class="ln a4" pathLength="1" d="M124 68H67" marker-end="url(#h)"/>
<text class="n a4" x="70" y="53">kept if passed:</text>
<text class="n a4" x="70" y="63">next round</text>""",
    ),
    "pipe-fork": Figure(
        240,
        128,
        "One session and a fork",
        "Diagram: a session with two turns and a fork that takes its own turn",
        "Each prompt piped into a session adds a turn to it. session.fork() starts a second session that reads the "
        "names of the first and keeps its own assignments; an object changed in place changes for both.",
        """
<text class="t" x="0" y="27">session</text>
<path class="ln" d="M40 24H236"/>
<g class="a1"><circle class="dot" cx="80" cy="24" r="2.5"/><text x="80" y="14" text-anchor="middle">s = peter("clean")</text></g>
<g class="a2"><circle class="dot" cx="164" cy="24" r="2.5"/><text x="164" y="14" text-anchor="middle">s | "count"</text></g>
<text class="t" x="0" y="57">fork</text>
<path class="ln a3" pathLength="1" d="M164 24C164 44 172 54 188 54H236"/>
<text class="a3" x="178" y="67">f = s.fork()</text>
<rect class="ln" x="48.5" y="82.5" width="76" height="30" rx="3"/>
<text class="t" x="56" y="95">namespace</text>
<text x="56" y="107">trial</text>
<text class="a1" x="90" y="107">clean</text>
<rect class="ln a3" pathLength="1" x="160.5" y="82.5" width="76" height="30" rx="3"/>
<text class="t a3" x="168" y="95">its own names</text>
<path class="ln a4" pathLength="1" d="M157 97H128" marker-end="url(#h)"/>
<text class="n a4" x="142.5" y="92" text-anchor="middle">reads</text>
<g class="a5"><circle class="dot" cx="214" cy="54" r="2.5"/><text x="214" y="45" text-anchor="middle">f("ranks")</text></g>
<g class="a6"><text x="168" y="107">clean</text><text class="n" x="236" y="124" text-anchor="end">assignments stay here</text></g>""",
    ),
    "decision-threshold": Figure(
        260,
        106,
        "Answers and min_confidence",
        "Diagram: the probabilities of three answers and the band that min_confidence leaves without an answer",
        "A yes or no decision, read as P(yes). The default threshold of 0.5 makes each probability True or False; "
        "min_confidence=0.8 gives no answer between 0.1 and 0.9.",
        """
<text x="0" y="31">abstracts</text>
<rect class="s1" x="55.5" y="20" width="5" height="16"/>
<path class="ln" d="M80 28H248M80 25V31M248 25V31M164 28V31"/>
<text class="n" x="80" y="44" text-anchor="middle">0</text>
<text class="n" x="164" y="44" text-anchor="middle">0.5</text>
<text class="n" x="248" y="44" text-anchor="middle">1</text>
<text class="n" x="74" y="44" text-anchor="end">P(yes)</text>
<path class="ln a1" pathLength="1" d="M47 28H51.5" marker-end="url(#h)"/>
<path class="ln a2" pathLength="1" d="M64 28H73" marker-end="url(#h)"/>
<g class="a2"><circle class="dot" cx="91.8" cy="28" r="2.2"/><text x="91.8" y="18" text-anchor="middle">cohort</text></g>
<g class="a2"><circle class="dot" cx="172.4" cy="28" r="2.2"/><text x="172.4" y="18" text-anchor="middle">pilot</text></g>
<g class="a2"><circle class="dot" cx="237.9" cy="28" r="2.2"/><text x="237.9" y="18" text-anchor="middle">trial</text></g>
<g class="a3"><text x="0" y="60">is_rct</text><text x="91.8" y="60" text-anchor="middle">False</text><text x="172.4" y="60" text-anchor="middle">True</text><text x="237.9" y="60" text-anchor="middle">True</text></g>
<path class="ln a4" pathLength="1" d="M96.8 79V87M96.8 83H231.2M231.2 79V87"/>
<text class="a4" x="164" y="77" text-anchor="middle">min_confidence=0.8</text>
<text class="n a4" x="93" y="86" text-anchor="end">0.1</text>
<text class="n a4" x="235" y="86">0.9</text>
<g class="a5"><text x="0" y="101">sure</text><text x="91.8" y="101" text-anchor="middle">False</text><text x="172.4" y="101" text-anchor="middle">no answer</text><text x="237.9" y="101" text-anchor="middle">True</text></g>""",
    ),
    "settings-layers": Figure(
        240,
        134,
        "Settings and their layers",
        "Diagram: settings layers, from the call argument over the session, the project file and the user file down "
        "to the defaults",
        "The strongest layer that sets a value wins: the call, then pyptr.config() for this Python session, the project's "
        ".pyptr/settings.json, your ~/.pyptr/settings.json and the defaults. Until you trust a project, its file can "
        "only make settings stricter.",
        """
<text x="118" y="12" text-anchor="middle">model</text>
<text x="160" y="12" text-anchor="middle">mode</text>
<text x="210" y="12" text-anchor="middle">max_turns</text>
<text class="n" x="0" y="62">call argument</text>
<text class="n" x="0" y="78">Python session</text>
<text class="n" x="0" y="94">project file</text>
<text class="n" x="0" y="110">user file</text>
<text class="n" x="0" y="126">defaults</text>
<g class="a1"><text x="160" y="126" text-anchor="middle">auto</text><text x="210" y="126" text-anchor="middle">50</text></g>
<text class="a2" x="118" y="110" text-anchor="middle">sonnet</text>
<text class="a3" x="160" y="94" text-anchor="middle">edits</text>
<text class="a4" x="118" y="78" text-anchor="middle">opus</text>
<text class="a4" x="210" y="62" text-anchor="middle">10</text>
<path class="ln a5" pathLength="1" d="M103.6 107.5H132.4"/>
<path class="ln a5" pathLength="1" d="M150.4 123.5H169.6"/>
<path class="ln a5" pathLength="1" d="M205.2 123.5H214.8"/>
<path class="ln a6" pathLength="1" d="M118 70V39" marker-end="url(#h)"/>
<path class="ln a6" pathLength="1" d="M160 86V39" marker-end="url(#h)"/>
<path class="ln a6" pathLength="1" d="M210 54V39" marker-end="url(#h)"/>
<g class="a7"><rect class="ln" x="94.5" y="19.5" width="145" height="16" rx="3"/><text class="t" x="0" y="30.5">this call uses</text><text x="118" y="30.5" text-anchor="middle">opus</text><text x="160" y="30.5" text-anchor="middle">edits</text><text x="210" y="30.5" text-anchor="middle">10</text></g>""",
    ),
    "mcp-two-ways": Figure(
        260,
        162,
        "MCP in both directions",
        "Diagram: pyptr calls an MCP server, and another agent calls pyptr through pyptr mcp",
        "Peter calls the tools of an MCP server as Python functions and gets Python values. Another agent starts "
        "pyptr mcp, which runs its code on the objects of the session you serve with pyptr.serve() and returns text "
        "and images.",
        """
<text class="t" x="130" y="12" text-anchor="middle">Python session</text>
<text class="n" x="130" y="23" text-anchor="middle">your objects</text>
<path class="ln" d="M130 28V148"/>
<rect class="ln" x="198.5" y="32.5" width="58" height="40" rx="3"/>
<text class="t" x="227.5" y="50" text-anchor="middle">server</text>
<text class="n" x="227.5" y="62" text-anchor="middle">stdio or HTTP</text>
<text class="t" x="256" y="12" text-anchor="end">pyptr as client</text>
<text x="256" y="24" text-anchor="end">peter.mcp.catalog</text>
<path class="ln a1" pathLength="1" d="M132 42H195" marker-end="url(#h)"/>
<text class="a1" x="163" y="37" text-anchor="middle">search()</text>
<text class="n a1" x="163" y="51" text-anchor="middle">JSON args</text>
<path class="ln a2" pathLength="1" d="M196 64H134" marker-end="url(#h)"/>
<text class="n a2" x="163" y="74" text-anchor="middle">a Python value</text>
<rect class="s2" x="0" y="88" width="22" height="32"/>
<text class="n" x="0" y="82">another agent</text>
<text class="t" x="0" y="147">pyptr as server</text>
<text x="0" y="159">pyptr.serve()</text>
<path class="ln a3" pathLength="1" d="M26 98H126" marker-end="url(#h)"/>
<text class="a3" x="76" y="93" text-anchor="middle">pyptr mcp</text>
<text class="n a3" x="76" y="108" text-anchor="middle">Python code</text>
<g class="a4"><rect class="ln" x="126.5" y="104.5" width="7" height="14"/><text x="138" y="115">measurements</text></g>
<path class="ln a5" pathLength="1" d="M126 132H26" marker-end="url(#h)"/>
<text class="n a5" x="76" y="127" text-anchor="middle">text and images</text>""",
    ),
    "app-versions": Figure(
        260,
        128,
        "Versions of an app",
        "Diagram: two versions of an app file, each served in turn from the Python session",
        "Each peter.app() call keeps app.py as a new version and serves it on 127.0.0.1 from the same Python process, "
        "on the objects themselves. The second call replaces the running app; v001 stays on disk.",
        """
<rect class="ln" x="0.5" y="4.5" width="44" height="18" rx="2"/>
<text x="9" y="16.5">app.py</text>
<text class="n" x="50" y="16.5">working copy</text>
<rect class="ln" x="170.5" y="4.5" width="89" height="115" rx="3"/>
<text class="t" x="178" y="17">Python session</text>
<text x="178" y="32">counts</text>
<path class="ln a1" pathLength="1" d="M6 23V56.5H12" marker-end="url(#h)"/>
<text class="a1" x="14" y="37">peter.app("counts")</text>
<g class="a2"><rect class="ln" x="14.5" y="46.5" width="72" height="20" rx="2"/><text class="t" x="20" y="59">v001/</text><text x="50" y="59">app.py</text></g>
<path class="ln a3" pathLength="1" d="M89 56.5H179" marker-end="url(#h)"/>
<text class="n a3" x="129" y="52" text-anchor="middle">served</text>
<g class="a3"><rect class="ln" x="182.5" y="46.5" width="70" height="66" rx="2"/><text class="t" x="217.5" y="78" text-anchor="middle">app</text><text x="217.5" y="90" text-anchor="middle">127.0.0.1</text></g>
<path class="ln a3" pathLength="1" d="M192 36V43" marker-end="url(#h)"/>
<path class="ln a4" pathLength="1" d="M6 56.5V102.5H12" marker-end="url(#h)"/>
<text class="n a4" x="14" y="82">edit app.py, call it again</text>
<g class="a5"><rect class="ln" x="14.5" y="92.5" width="72" height="20" rx="2"/><text class="t" x="20" y="105">v002/</text><text x="50" y="105">app.py</text></g>
<path class="ln a6" pathLength="1" d="M89 102.5H179" marker-end="url(#h)"/>
<text class="n a6" x="129" y="98" text-anchor="middle">served instead</text>
<text class="n a7" x="14" y="124">each version is kept</text>""",
    ),
    "coach-loop": Figure(
        229,
        252,
        "One coaching call",
        "Flow diagram: one pyptr.coach() call",
        "One coaching call. Two coaches read the first run and propose coaching, each proposal does the task once, "
        "the composer keeps what visibly helped, and code decides whether the final run's coaching is kept. The "
        "result is a harness, so it can be coached again.",
        """
<rect class="ln" x="60.5" y="4.5" width="119" height="30" rx="3"/>
<text class="t" x="120" y="17" text-anchor="middle">harness</text>
<text class="n" x="120" y="28" text-anchor="middle">note, skills, review, rules</text>
<path class="ln a1" pathLength="1" d="M120 37V47" marker-end="url(#h)"/>
<circle class="ln a1" pathLength="1" cx="120" cy="54" r="4.5"/>
<text class="n a1" x="129" y="57">try</text>
<rect class="s2" x="60.5" y="70" width="11" height="16"/>
<rect class="s2" x="168.5" y="70" width="11" height="16"/>
<text class="n" x="55" y="81" text-anchor="end">procedure</text>
<text class="n" x="185" y="81">domain</text>
<path class="ln a2" pathLength="1" d="M115 57L76 71" marker-end="url(#h)"/>
<path class="ln a2" pathLength="1" d="M125 57L164 71" marker-end="url(#h)"/>
<path class="ln a3" pathLength="1" d="M66 90V100" marker-end="url(#h)"/>
<path class="ln a3" pathLength="1" d="M174 90V100" marker-end="url(#h)"/>
<circle class="ln a3" pathLength="1" cx="66" cy="107" r="4.5"/>
<circle class="ln a3" pathLength="1" cx="174" cy="107" r="4.5"/>
<text class="n a3" x="75" y="110">probe</text>
<text class="n a3" x="183" y="110">probe</text>
<rect class="s2" x="114.5" y="124" width="11" height="16"/>
<text class="n" x="131" y="135">composer</text>
<path class="ln a4" pathLength="1" d="M70 111L110 128" marker-end="url(#h)"/>
<path class="ln a4" pathLength="1" d="M170 111L130 128" marker-end="url(#h)"/>
<path class="ln a5" pathLength="1" d="M120 144V154" marker-end="url(#h)"/>
<circle class="ln a5" pathLength="1" cx="120" cy="161" r="4.5"/>
<text class="n a5" x="129" y="164">final</text>
<path class="ln a6" pathLength="1" d="M120 166V175" marker-end="url(#h)"/>
<rect class="dot a6" x="94" y="178" width="52" height="2"/>
<text class="t a6" x="152" y="182">code decides</text>
<text class="n a6" x="152" y="192">your check,</text>
<text class="n a6" x="152" y="201">no riskier action</text>
<path class="ln a7" pathLength="1" d="M108 183L84 215" marker-end="url(#h)"/>
<path class="ln a7" pathLength="1" d="M132 183L156 215" marker-end="url(#h)"/>
<g class="a7"><rect class="ln" x="24.5" y="218.5" width="96" height="30" rx="3"/><text class="t" x="72" y="231" text-anchor="middle">new harness</text><text class="n" x="72" y="242" text-anchor="middle">kept if checks pass</text></g>
<g class="a7"><rect class="ln" x="130.5" y="218.5" width="96" height="30" rx="3"/><text class="t" x="178" y="231" text-anchor="middle">starting harness</text><text class="n" x="178" y="242" text-anchor="middle">returned otherwise</text></g>
<path class="ln a7" pathLength="1" d="M24 233.5H12V19H56" marker-end="url(#h)"/>
<text class="n a7" x="16" y="50">coach</text>
<text class="n a7" x="16" y="60">again</text>""",
        x=11,
    ),
    "one-turn": Figure(
        260,
        158,
        "One turn",
        "Sequence diagram: one turn between the Python session and the model",
        "One turn, read from the top. The model receives the prompt and a description of your objects and asks for a "
        "tool; the call passes the permission check, its Python code runs on the objects in your session, and the "
        "result goes back with the next request, until the model answers.",
        """
<text class="t" x="36" y="16" text-anchor="middle">Python session</text>
<text class="n" x="36" y="28" text-anchor="middle">your objects</text>
<path class="ln" d="M36 34V154"/>
<rect class="s2" x="195" y="4" width="22" height="32"/>
<text class="n" x="222" y="22">model</text>
<path class="ln" d="M206 40V154"/>
<path class="ln a1" pathLength="1" d="M38 52H202" marker-end="url(#h)"/>
<text class="n a1" x="121" y="47" text-anchor="middle">request: prompt, object descriptions</text>
<path class="ln a2" pathLength="1" d="M204 80H133" marker-end="url(#h)"/>
<text class="n a2" x="168" y="75" text-anchor="middle">tool call</text>
<rect class="dot" x="128" y="72" width="2" height="16"/>
<text class="n" x="129" y="98" text-anchor="middle">permission check</text>
<path class="ln a3" pathLength="1" d="M125 80H42" marker-end="url(#h)"/>
<text class="n a3" x="84" y="75" text-anchor="middle">Python code</text>
<g class="a3"><rect class="ln" x="32.5" y="84.5" width="7" height="14"/><text x="27" y="95" text-anchor="end">fit</text></g>
<path class="ln a4" pathLength="1" d="M42 118H202" marker-end="url(#h)"/>
<text class="n a4" x="121" y="113" text-anchor="middle">next request: the result</text>
<path class="ln a5" pathLength="1" d="M208 118H220V84H211" marker-end="url(#h)"/>
<text class="n a5" x="224" y="104">repeats</text>
<path class="ln a6" pathLength="1" d="M204 142H40" marker-end="url(#h)"/>
<text class="n a6" x="121" y="137" text-anchor="middle">answer</text>
<text class="a7" x="121" y="153" text-anchor="middle">session.text</text>""",
    ),
    "growing-prompt": Figure(
        252,
        112,
        "Requests of a session",
        "Diagram: three requests to a model; each repeats the one before and adds a piece at its end",
        "Each request repeats the one before and adds to its end, so the provider can read the repeated part from its cache.",
        """
<text class="n" x="0" y="30">request 1</text>
<text class="n" x="0" y="66">request 2</text>
<text class="n" x="0" y="102">request 3</text>
<g class="a1"><text class="n" x="45" y="16">system, tools, first message</text><rect class="s2" x="45" y="20" width="96" height="14"/></g>
<path class="ln a2" pathLength="1" d="M125 37V53" marker-end="url(#h)"/>
<g class="a2"><text class="n" x="45" y="52">read from the cache</text><rect class="ln" x="45.5" y="56.5" width="95" height="13"/></g>
<g class="a3"><text class="n" x="141" y="52">+ code, output</text><rect class="s2" x="141" y="56" width="46" height="14"/></g>
<path class="ln a4" pathLength="1" d="M125 73V89" marker-end="url(#h)"/>
<g class="a4"><text class="n" x="45" y="88">read from the cache</text><rect class="ln" x="45.5" y="92.5" width="141" height="13"/></g>
<g class="a5"><text class="n" x="187" y="88">+ code, output</text><rect class="s2" x="187" y="92" width="46" height="14"/></g>""",
    ),
    "permission-order": Figure(
        260,
        84,
        "The order of the permission check",
        "Diagram: an action of agent code meets the deny, ask and allow rules in this order, and then the mode",
        "A deny rule comes first, then ask, then allow; the mode decides what no rule names.",
        """
<text class="t" x="0" y="37">action</text>
<path class="ln a1" pathLength="1" d="M31 34H61" marker-end="url(#h)"/>
<g class="a1"><rect class="dot" x="66" y="25" width="2" height="18"/><text x="67" y="17" text-anchor="middle">deny</text></g>
<path class="ln a1" pathLength="1" d="M67 47V61" marker-end="url(#h)"/>
<text class="n a1" x="67" y="73" text-anchor="middle">refused</text>
<path class="ln a2" pathLength="1" d="M71 34H113" marker-end="url(#h)"/>
<g class="a2"><rect class="dot" x="118" y="25" width="2" height="18"/><text x="119" y="17" text-anchor="middle">ask</text></g>
<path class="ln a2" pathLength="1" d="M119 47V61" marker-end="url(#h)"/>
<text class="n a2" x="119" y="73" text-anchor="middle">you decide</text>
<path class="ln a3" pathLength="1" d="M123 34H165" marker-end="url(#h)"/>
<g class="a3"><rect class="dot" x="170" y="25" width="2" height="18"/><text x="171" y="17" text-anchor="middle">allow</text></g>
<path class="ln a3" pathLength="1" d="M171 47V61" marker-end="url(#h)"/>
<text class="n a3" x="171" y="73" text-anchor="middle">runs</text>
<path class="ln a4" pathLength="1" d="M175 34H217" marker-end="url(#h)"/>
<text class="t a4" x="222" y="37">mode</text>
<text class="n a4" x="230" y="73" text-anchor="middle">decides the rest</text>
<path class="ln a4" pathLength="1" d="M230 47V61" marker-end="url(#h)"/>""",
    ),
}


def svg(figure: Figure) -> str:
    """The standalone SVG file."""
    width, height, title, alt, _, drawing, x = figure
    head = HEAD.format(
        x=x,
        width=width,
        height=height,
        shown_width=width * SCALE,
        shown_height=height * SCALE,
        title=escape(title, quote=False),
        alt=escape(alt, quote=False),
    )
    return f"{head}{drawing}\n</svg>\n"


def readme() -> str:
    """The alternative text and the caption of every figure."""
    rows = "".join(f"| `{name}.svg` | {figure.alt} | {figure.caption} |\n" for name, figure in FIGURES.items())
    return (
        "# Figures\n\nWritten by `dev/figures.py`: edit that file, not these. `<file>.svg#dark` shows the dark colors."
        f"\n\n| File | Alt text | Caption |\n|---|---|---|\n{rows}"
    )


def files() -> dict[str, str]:
    """Every file of the folder by name."""
    return {"README.md": readme()} | {f"{name}.svg": svg(figure) for name, figure in FIGURES.items()}


if __name__ == "__main__":
    FOLDER.mkdir(parents=True, exist_ok=True)
    for name, text in files().items():
        (FOLDER / name).write_text(text, encoding="utf-8", newline="\n")
