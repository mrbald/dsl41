"""The simulation coverage register's rows, as literal data (DL-209).

Every row is a plain mapping validated into `simulation_register.Behaviour`
at import. The members are LITERAL here on purpose: deriving them from the
inventories would make the register agree with the code by construction and
catch nothing. The test derives the domains instead and fails on a member
with no row, and on a row whose member the code lacks.

Fixture strings are interpreted by `tests/test_simulation_register.py`
according to the surface's fixture kind (jil, cond, scenario, profile,
outcome) -- one kind per surface, the test's own table. A row does not say
its kind (DL-75).

This module imports nothing from `simulation_register`: the data is plain,
so the dependency runs one way and the two files never form a cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

Row = dict[str, object]

SUPPORTED = "supported"
PROVISIONAL = "provisional"
REFUSED = "refused"
PASSTHROUGH = "passthrough"

#: Every open question the calendar sandbox protocol discriminates at once.
_CAL_PROTOCOL = "Q8b / Q8c / Q8d"


# ------------------------------------------------------------------ fixtures

MACHINE_BLOCK = "insert_machine: M0\ntype: a\nnode_name: localhost"
JOB_BLOCK = "insert_job: J0\njob_type: c\ncommand: true\nmachine: M0"
#: the same job with a machine-load demand, so a pool WARN has something to fire on
LOADED_JOB_BLOCK = JOB_BLOCK + "\njob_load: 1"
RESOURCE_BLOCK = "insert_resource: R0\nres_type: R\namount: 4"
DEPLETABLE_BLOCK = RESOURCE_BLOCK.replace("res_type: R", "res_type: D")
BOX_BLOCK = "insert_job: BOX0\njob_type: b"
CYCLE_NAME = "CY0"
CYCLE_BLOCK = f"cycle: {CYCLE_NAME}\nstart_date: 01/01/2026\nend_date: 03/31/2026"
HOLCAL_NAME = "HOLS"
HOLCAL_BLOCK = f"calendar: {HOLCAL_NAME}\n01/01/2026"


def _nested(rule: str, depth: int) -> str:
    """`rule` wrapped in `depth` parenthesis pairs."""
    return "(" * depth + rule + ")" * depth


def _weekly_dates(first: str, count: int) -> str:
    """`count` consecutive weekly date rows from `first` (mm/dd/yyyy)."""
    day = datetime.strptime(first, "%m/%d/%Y").date()
    return "\n".join((day + timedelta(days=7 * week)).strftime("%m/%d/%Y") for week in range(count))


#: A holiday calendar that blanks every workday for longer than the 366-day
#: walk cap: 60 consecutive Mondays, against a Monday-only workday mask.
#: Anything shorter lets the walk land, and proves nothing.
STARVED_HOLCAL_BLOCK = f"calendar: {HOLCAL_NAME}\n" + _weekly_dates("01/06/2025", 60)


def _estate(*blocks: str) -> str:
    """One JIL file from statement blocks, blank-line separated."""
    return "\n\n".join(block.strip("\n") for block in blocks) + "\n"


def _job(*extra: str, **attrs: str | None) -> str:
    """The base estate with `attrs` overriding the job's own three; a None
    value drops that attribute. `extra` appends whole statements after it."""
    fields: dict[str, str | None] = {"job_type": "c", "command": "true", "machine": "M0"}
    fields.update(attrs)
    body = "".join(f"{key}: {value}\n" for key, value in fields.items() if value is not None)
    return _estate(MACHINE_BLOCK, "insert_job: J0\n" + body, *extra)


def _machine_estate(kind: str) -> str:
    """The base estate whose machine is of `kind`; a virtual one gets a member."""
    if kind == "v":
        return _estate(
            "insert_machine: M0\ntype: v\nmachine: A1",
            "insert_machine: A1\ntype: a\nnode_name: localhost",
            JOB_BLOCK,
        )
    return _estate(f"insert_machine: M0\ntype: {kind}\nnode_name: localhost", JOB_BLOCK)


def _stmt(text: str) -> str:
    """The base estate plus one more statement."""
    return _estate(MACHINE_BLOCK, JOB_BLOCK, text)


def _cal(*lines: str, cyccal: bool = False, holcal: bool = False) -> str:
    """The base estate plus one extended calendar carrying `lines`.

    `cyccal`/`holcal` add the `cyccal:`/`holcal:` line AND the cycle or
    standard calendar it names. A calendar whose dependency is absent parses
    and lowers but cannot COMPILE, and a scope fixture the engine refuses to
    read proves nothing (the compile gate in the test enforces this)."""
    body = list(lines)
    extra: list[str] = []
    if cyccal:
        body.append(f"cyccal: {CYCLE_NAME}")
        extra.append(CYCLE_BLOCK)
    if holcal:
        body.append(f"holcal: {HOLCAL_NAME}")
        extra.append(HOLCAL_BLOCK)
    calendar = "extended_calendar: EC0\n" + "".join(f"{line}\n" for line in body)
    return _estate(MACHINE_BLOCK, JOB_BLOCK, calendar, *extra)


def _scn(jil: str, *events: str) -> str:
    """A scenario fixture: JIL, then `--`, then one event per line
    (`<minutes> <KIND> [key=value ...]`)."""
    return jil.rstrip("\n") + "\n--\n" + "".join(f"{event}\n" for event in events)


BASE_JIL = _estate(MACHINE_BLOCK, JOB_BLOCK)
#: the quiet estate for rows the base estate itself would trigger
GLOBAL_JIL = "insert_global: G0\nvalue: 0\n"

TICKER_BLOCK = "insert_job: TICK\njob_type: c\ncommand: true\nmachine: M0"
SCHEDULED_JOB = _job(date_conditions="1", days_of_week="all", start_times='"08:00"')


# ------------------------------------------------------------------ builders


def _row(**kw: object) -> Row:
    return dict(kw)


def _rows(
    surface: str,
    members: tuple[str, ...],
    *,
    klass: str,
    cite: str,
    effect: str,
    trigger: Callable[[str], str],
    quiet: str | None = None,
    **extra: object,
) -> tuple[Row, ...]:
    """One ruling over a literal tuple of members, with a templated trigger.
    `{member}` in `cite` and `effect` expands to the member."""
    return tuple(
        _row(
            surface=surface,
            member=member,
            klass=klass,
            cite=cite.format(member=member),
            effect=effect.format(member=member),
            trigger=trigger(member),
            quiet=quiet,
            **extra,
        )
        for member in members
    )


# ------------------------------------------------------------------ statement

_REFUSED_STATEMENTS: tuple[str, ...] = (
    "delete_blob",
    "delete_box",
    "delete_connectionprofile",
    "delete_glob",
    "delete_global",
    "delete_job",
    "delete_job_type",
    "delete_machine",
    "delete_monbro",
    "delete_resource",
    "delete_xinst",
    "insert_blob",
    "insert_connectionprofile",
    "insert_glob",
    "insert_job_type",
    "insert_monbro",
    "override_job",
    "rename_job",
    "update_blob",
    "update_connectionprofile",
    "update_glob",
    "update_job",
    "update_job_type",
    "update_machine",
    "update_monbro",
    "update_resource",
    "update_xinst",
)

STATEMENT_ROWS: tuple[Row, ...] = (
    _row(
        surface="statement",
        member="insert_job",
        klass=SUPPORTED,
        cite="DL-29",
        effect="a job definition is lowered whole: linkage, semantics, schedule and exec spec",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="statement",
        member="insert_machine",
        klass=SUPPORTED,
        cite="DL-49",
        effect="a machine definition is lowered to its type, node_name and pool members",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="statement",
        member="insert_global",
        revision=3,
        klass=SUPPORTED,
        cite="SEM-08",
        effect="the declared value is the global's value on a run root's first start and at"
        " an update that adds the statement while the global has no row; a restart sets"
        " nothing (SEM-08)",
        trigger=_stmt("insert_global: G0\nvalue: 0"),
    ),
    _row(
        surface="statement",
        member="insert_resource",
        klass=SUPPORTED,
        cite="DL-50",
        effect="a resource definition sizes one capacity bucket",
        trigger=_stmt(RESOURCE_BLOCK),
    ),
    _row(
        surface="statement",
        member="insert_xinst",
        klass=SUPPORTED,
        cite="SEM-07",
        effect="an external-instance definition is carried; cross-instance atoms read it by name",
        trigger=_stmt("insert_xinst: X0\nxtype: a"),
    ),
    _row(
        surface="statement",
        member="calendar",
        klass=SUPPORTED,
        cite="SEM-36, DL-36",
        effect="a standard calendar's date rows become the day set holcal and run_calendar read",
        trigger=_stmt("calendar: SC0\n01/01/2026"),
    ),
    _row(
        surface="statement",
        member="extended_calendar",
        klass=SUPPORTED,
        cite="SEM-36, DL-36",
        effect="an extended calendar's rules compile to a day generator",
        trigger=_stmt("extended_calendar: EC0\ncondition: DAILY"),
    ),
    _row(
        surface="statement",
        member="ext_calendar",
        klass=SUPPORTED,
        cite="SEM-36, DL-60",
        effect="the Manage Calendars spelling of extended_calendar, accepted as input leniency",
        trigger=_stmt("ext_calendar: EC1\ncondition: DAILY"),
    ),
    _row(
        surface="statement",
        member="cycle",
        klass=SUPPORTED,
        cite="SEM-39",
        effect="a cycle's start_date/end_date pairs become the periods cycle-scoped"
        " tokens count in",
        trigger=_stmt("cycle: CY0\nstart_date: 01/01/2026\nend_date: 03/31/2026"),
    ),
) + _rows(
    "statement",
    _REFUSED_STATEMENTS,
    klass=REFUSED,
    cite="ir._Lowerer.run, DL-29",
    effect="lowering refuses {member}: merging and out-of-scope object classes are"
    " semantics this compiler does not model",
    trigger=lambda m: _stmt(f"{m}: X0"),
)


# ------------------------------------------------------------------ job_attr

_ANNOTATION_ATTRS: tuple[str, ...] = (
    "notification_emailaddress",
    "notification_emailaddress_on_alarm",
    "notification_emailaddress_on_failure",
    "notification_emailaddress_on_success",
    "notification_emailaddress_on_terminated",
    "notification_msg",
)

_FW_JOB = {"job_type": "f", "command": None, "watch_file": "/tmp/watched"}

JOB_ATTR_ROWS: tuple[Row, ...] = (
    _rows(
        "job_attr",
        _ANNOTATION_ATTRS,
        klass=PASSTHROUGH,
        cite="dossier ss5, DL-32",
        effect="notification text is carried; known-unsupported warns when nonempty (DL-466)",
        trigger=lambda m: _job(**{m: "x"}),
    )
    + (
        _row(
            surface="job_attr",
            member="description",
            klass=PASSTHROUGH,
            cite="DL-466",
            effect="descriptive metadata stays quiet on every record kind",
            trigger=_job(description="text"),
        ),
        *(
            _row(
                surface="job_attr",
                member=name,
                klass=PASSTHROUGH,
                cite="runtime_policy.job_policy",
                effect="validated and carried; known-unsupported warns for active values (DL-466)",
                trigger=_job(**{name: value}),
            )
            for name, value in (
                ("min_run_alarm", "1"),
                ("send_notification", "1"),
            )
        ),
        *(
            _row(
                surface="job_attr",
                member=name,
                klass=SUPPORTED,
                cite="runner-design ss4, DL-469",
                effect=effect,
                trigger=_job(**{name: value}),
            )
            for name, value, effect in (
                ("alarm_if_fail", "y", "resolved Boolean on job_failure; site hooks decide alerts"),
                (
                    "alarm_if_terminated",
                    "y",
                    "explicit Boolean on job_terminated; site hooks decide alerts",
                ),
                (
                    "max_run_alarm",
                    "1",
                    "positive minutes override the hook's global long-running threshold; zero keeps it",
                ),
            )
        ),
        _row(
            surface="job_attr",
            member="alarm_if_terminated",
            facet="default",
            klass=PROVISIONAL,
            cite="runner-design ss4, DL-469",
            effect="omission resolves true; the AutoSys default is unverified; no label was opened",
            trigger=_job(),
            quiet=_job(alarm_if_terminated="n"),
        ),
        *(
            _row(
                surface="job_attr",
                member=name,
                klass=REFUSED,
                cite="runtime_policy.job_policy",
                effect=effect,
                trigger=_job(**{name: value}),
            )
            for name, value, effect in (
                (
                    "heartbeat_interval",
                    "1",
                    "positive intervals refuse: no qualified heartbeat contract",
                ),
                (
                    "notification_template",
                    "template",
                    "nonempty templates refuse: lookup grammar is unqualified",
                ),
                (
                    "notification_alarm_types",
                    "MAXRUNALARM",
                    "nonempty alarm filters refuse: grammar is unqualified",
                ),
                (
                    "shell",
                    "/bin/sh",
                    "explicit JIL shell refuses; engine.job_shell is the configuration interface",
                ),
            )
        ),
        _row(
            surface="job_attr",
            member="application",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="the application tag is carried; nothing schedules or reports by it; known-unsupported warns (DL-466)",
            trigger=_job(application="1"),
        ),
        _row(
            surface="job_attr",
            member="auto_delete",
            klass=REFUSED,
            cite="runtime_policy.job_policy",
            effect="automatic deletion is refused because it would mutate the configured estate",
            trigger=_job(auto_delete="1"),
        ),
        _row(
            surface="job_attr",
            member="avg_runtime",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="the statistics seed is carried; no runtime estimate is computed from it; known-unsupported warns (DL-466)",
            trigger=_job(avg_runtime="1"),
        ),
        _row(
            surface="job_attr",
            member="chk_files",
            klass=REFUSED,
            cite="runner_preflight._execution_input_preflight, DL-240",
            effect="carried verbatim; never applied; real execution refuses it at"
            " preflight; rehearse and compile are unaffected; inert on a BOX (SEM-10)",
            trigger=_job(chk_files="1"),
        ),
        _row(
            surface="job_attr",
            member="elevated",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="no privilege elevation happens; the child runs as the invoking user; known-unsupported warns (DL-466)",
            trigger=_job(elevated="1"),
        ),
        _row(
            surface="job_attr",
            member="group",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="the group tag is carried; nothing schedules or reports by group; known-unsupported warns (DL-466)",
            trigger=_job(group="1"),
        ),
        _row(
            surface="job_attr",
            member="interactive",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="no interactive terminal is attached to the child process; known-unsupported warns (DL-466)",
            trigger=_job(interactive="1"),
        ),
        _row(
            surface="job_attr",
            member="job_class",
            klass=REFUSED,
            cite="runtime_policy.job_policy",
            effect="job classes are refused because class capacity is unqualified",
            trigger=_job(job_class="1"),
        ),
        _row(
            surface="job_attr",
            member="machine_method",
            klass=PASSTHROUGH,
            cite="dossier ss5, DL-32",
            effect="per-member placement method is not implemented; DL-49 resolves placement; known-unsupported warns (DL-466)",
            trigger=_job(machine_method="1"),
        ),
        _row(
            surface="job_attr",
            member="permission",
            klass=REFUSED,
            cite="runtime_policy.job_policy",
            effect="per-job permissions are refused; engine access policy applies",
            trigger=_job(permission="1"),
        ),
        _row(
            surface="job_attr",
            member="ulimit",
            klass=SUPPORTED,
            cite="runtime_policy.job_limits, DL-492",
            effect="CMD child resource limits apply before the shell starts; profiles can lower them",
            trigger=_job(ulimit='n="1,2"'),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="job_load",
            klass=SUPPORTED,
            cite="DL-50, DL-247",
            effect="the machine-load units a start holds against the machine's max_load;"
            " only a positive priority checks them, while an unset or zero priority and a"
            " forced start skip the check and still hold the units",
            trigger=_job(job_load="1", priority="1"),
        ),
        _row(
            surface="job_attr",
            member="job_load",
            facet="absent",
            klass=PROVISIONAL,
            cite="DL-50, ir.JobIR.job_load_units",
            label="Qr4",
            sites=("ir.JobIR.job_load_units#1",),
            effect="a job with no job_load demands zero machine-load units, so it never"
            " waits for load itself; with a positive priority it can still queue behind a"
            " higher-priority load waiter on its machine",
            trigger=_job(),
            quiet=_job(job_load="1"),
        ),
        _row(
            surface="job_attr",
            member="priority",
            klass=SUPPORTED,
            cite="DL-50, DL-247, DL-255",
            effect="orders the QUE_WAIT queue, lower number first; a positive priority"
            " makes a start check machine load, a job waiting for load blocks every"
            " lower positive priority on its machine, and a job past its load check"
            " that waits on a named resource blocks every lower positive priority"
            " naming any resource it names",
            trigger=_job(priority="10"),
        ),
        _row(
            surface="job_attr",
            member="priority",
            facet="unset-order",
            klass=PROVISIONAL,
            cite="DL-50, DL-247, capacity.CapacityPool.sorted_waiters",
            label="Qr2",
            sites=(
                "capacity.CapacityPool.sorted_waiters.key#1",
                "ir.JobIR.priority_value#1",
            ),
            effect="a resource waiter with no priority is assumed to sort behind every"
            " declared priority, explicit 0 included, though the vendor default is 0",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
            quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)", priority="1"),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="days_of_week",
            klass=SUPPORTED,
            cite="SEM-30, SEM-31",
            effect="the days a schedule tick may fall on, as two-letter tokens or `all`",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", days_of_week="all"),
        ),
        _row(
            surface="job_attr",
            member="run_calendar",
            klass=SUPPORTED,
            cite="SEM-30, DL-56",
            effect="the named calendar whose days are the schedule's day set",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", run_calendar=f'"{HOLCAL_NAME}"'),
        ),
        _row(
            surface="job_attr",
            member="exclude_calendar",
            klass=SUPPORTED,
            cite="SEM-30, DL-56",
            effect="the named calendar whose days are subtracted from the schedule's day set",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", exclude_calendar=f'"{HOLCAL_NAME}"'),
        ),
        _row(
            surface="job_attr",
            member="start_times",
            klass=SUPPORTED,
            cite="SEM-32",
            effect="the wall-clock times a schedule tick fires at on an eligible day",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", start_times='"08:00"'),
        ),
        _row(
            surface="job_attr",
            member="start_mins",
            klass=SUPPORTED,
            cite="SEM-32",
            effect="the minutes past each hour a schedule tick fires at on an eligible day",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", start_mins="0,30"),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            klass=SUPPORTED,
            cite="SEM-33",
            effect="a gate, not a trigger: a start outside the window defers or drops,"
            " never fires early; a box start decides it for a waiting member (DL-246)",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", run_window='"09:00-10:00"'),
        ),
        _row(
            surface="job_attr",
            member="timezone",
            klass=SUPPORTED,
            cite="SEM-35",
            effect="the zone every schedule time on this job is read in",
            trigger=_job(HOLCAL_BLOCK, date_conditions="1", timezone="UTC"),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            klass=SUPPORTED,
            cite="SEM-34",
            effect="the RELATIVE form arms an alarm: a missed start raises MUST_START_ALARM"
            " and changes no status",
            trigger=_job(
                HOLCAL_BLOCK,
                date_conditions="1",
                start_times='"08:00"',
                must_start_times='"+30"',
            ),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            klass=SUPPORTED,
            cite="SEM-34",
            effect="the RELATIVE form arms an alarm: a missed completion raises"
            " MUST_COMPLETE_ALARM and changes no status",
            trigger=_job(
                HOLCAL_BLOCK,
                date_conditions="1",
                start_times='"08:00"',
                must_complete_times='"+45"',
            ),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="days_of_week",
            facet="absent",
            klass=PROVISIONAL,
            cite="SEM-30, job_timer",
            label="E10",
            sites=("job_timer.<module>#1",),
            effect="a schedule with no days_of_week is read as every day",
            trigger=_job(date_conditions="1", start_times='"08:00"'),
            quiet=_job(date_conditions="1", days_of_week="all", start_times='"08:00"'),
        ),
        _row(
            surface="job_attr",
            member="timezone",
            facet="dst-fold",
            klass=SUPPORTED,
            cite="SEM-32, SEM-35, DL-260, timezones.start_time_instants",
            effect="on a one-hour DST change at 02:00 local, start_times in the repeated"
            " hour fire once, in the second pass, and start_mins fire in both passes; a"
            " start time in the missing hour fires in the first minute of 03:00 with its"
            " minute as seconds (2:05 at 3:00:05), only the first such start time fires,"
            " and start_mins ticks in the missing hour do not exist. The"
            " dst-start-times=fold0 switch selects the fold=0 conversion instead",
            trigger=_job(date_conditions="1", timezone="Europe/Berlin", start_times='"02:30"'),
            quiet=_job(date_conditions="1", timezone="UTC", start_times='"02:30"'),
        ),
        _row(
            surface="job_attr",
            member="timezone",
            facet="dst-other-shape",
            klass=PROVISIONAL,
            cite="SEM-32, DL-260, timezones.start_time_instants",
            effect="a DST change of another shape (a half-hour change, a change at another"
            " hour) keeps the fold=0 conversion of start_times and start_mins: the"
            " vendor's rules are unverified there, and no label was opened for it",
            trigger=_job(
                date_conditions="1", timezone="Australia/Lord_Howe", start_times='"02:15"'
            ),
            quiet=_job(date_conditions="1", timezone="UTC", start_times='"02:15"'),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            facet="absolute",
            klass=SUPPORTED,
            cite="SEM-34, DL-253, oracle.Oracle._absolute_deadline",
            bound="00:00-71:59",
            effect="an ABSOLUTE must_start_times, 00:00-71:59, arms MUST_START_ALARM at the"
            " slot's must time on the tick's local day, hours 24-71 on the days after;"
            " 72:00 and above, a time below its own start time and a time not earlier"
            " than the next later start time of the same day are refused at lowering;"
            " the day's latest start time is not checked, its next run depending on"
            " the calendar",
            trigger=_job(date_conditions="1", start_times='"08:00"', must_start_times='"32:30"'),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_start_times='"+30"'),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            facet="absolute",
            klass=SUPPORTED,
            cite="SEM-34, DL-253, oracle.Oracle._absolute_deadline",
            bound="00:00-71:59",
            effect="an ABSOLUTE must_complete_times, 00:00-71:59, arms MUST_COMPLETE_ALARM at"
            " the slot's must time on the tick's local day, hours 24-71 on the days after;"
            " 72:00 and above, a time below its own start time and a time not earlier"
            " than the next later start time of the same day are refused at lowering;"
            " the day's latest start time is not checked, its next run depending on"
            " the calendar",
            trigger=_job(date_conditions="1", start_times='"08:00"', must_complete_times='"33:30"'),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_complete_times='"+45"'),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            facet="dst",
            klass=SUPPORTED,
            cite="SEM-34, DL-253, oracle_schedule._must_instant",
            effect="an absolute must time in a spring change's missing hour is due in the"
            " first minute of the next hour (2:05 is 3:00:05); in a fall change's repeated"
            " hour it takes the first pass, or the second when the start is in that hour"
            " too; other change shapes keep the fold=0 conversion",
            trigger=_job(
                date_conditions="1",
                timezone="America/New_York",
                start_times='"01:00"',
                must_start_times='"02:05"',
            ),
            quiet=_job(date_conditions="1", start_times='"01:00"', must_start_times='"02:05"'),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            facet="dst",
            klass=SUPPORTED,
            cite="SEM-34, DL-253, oracle_schedule._must_instant",
            effect="an absolute must time in a spring change's missing hour is due in the"
            " first minute of the next hour (2:45 is 3:00:45), and at 3:00:59 when a start"
            " in the missing hour would run after it; in a fall change's repeated hour it"
            " takes the first pass, or the second when the start is in that hour too",
            trigger=_job(
                date_conditions="1",
                timezone="America/New_York",
                start_times='"02:45"',
                must_complete_times='"03:00"',
            ),
            quiet=_job(date_conditions="1", start_times='"02:45"', must_complete_times='"03:00"'),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            facet="before-tick",
            klass=PROVISIONAL,
            cite="SEM-34, DL-253, DL-260, oracle.Oracle._absolute_deadline",
            effect="an absolute must time that resolves before its tick is due at the tick:"
            " both values reach it -- fold0 ticks a start in a spring change's missing hour"
            " past the gap, after the vendor's first minute of the next hour; vendor reaches"
            " it too on a change shape dst_change does not name, such as Europe/London's"
            " spring change; lowering refuses a must time below its own start time, so no"
            " other input reaches the pin, and no label was opened for it",
            trigger=_job(
                date_conditions="1",
                timezone="America/New_York",
                start_times='"02:45"',
                must_start_times='"03:00"',
            ),
            quiet=_job(date_conditions="1", start_times='"02:45"', must_start_times='"03:10"'),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            facet="before-tick",
            klass=PROVISIONAL,
            cite="SEM-34, DL-253, DL-260, oracle.Oracle._absolute_deadline",
            effect="an absolute must time that resolves before its tick is due at the tick:"
            " both values reach it -- fold0 ticks a start in a spring change's missing hour"
            " past the gap, after the vendor's first minute of the next hour; vendor reaches"
            " it too on a change shape dst_change does not name, such as Europe/London's"
            " spring change; lowering refuses a must time below its own start time, so no"
            " other input reaches the pin, and no label was opened for it",
            trigger=_job(
                date_conditions="1",
                timezone="America/New_York",
                start_times='"02:45"',
                must_complete_times='"03:00"',
            ),
            quiet=_job(date_conditions="1", start_times='"02:45"', must_complete_times='"03:10"'),
        ),
        _row(
            surface="job_attr",
            member="exclude_calendar",
            facet="two-year-probe",
            klass=SUPPORTED,
            cite="DL-56, DL-57, runner_preflight._calendar_preflight",
            bound="732 dates inclusive, anchor through anchor+731 days",
            effect="preflight WARNs when the exclusion covers every eligible day it probes"
            " -- 732 dates inclusive, anchor through anchor+731 days; absence is proven"
            " within that bound only, and the run is warned, not refused",
            trigger=_job(
                HOLCAL_BLOCK,
                date_conditions="1",
                days_of_week="all",
                exclude_calendar=f'"{HOLCAL_NAME}"',
            ),
            quiet=_job(date_conditions="1", days_of_week="all"),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            facet="unmatched-slot",
            klass=PROVISIONAL,
            cite="SEM-34, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset",
            effect="an instant matching no start time uses the first offset, and an absolute"
            " form arms nothing there; no label was opened for the corner",
            trigger=_job(
                date_conditions="1", start_times='"08:00,12:00"', must_start_times='"+30,+60"'
            ),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_start_times='"+30"'),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            facet="unmatched-slot",
            klass=PROVISIONAL,
            cite="SEM-34, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset",
            effect="an instant matching no start time uses the first offset, and an absolute"
            " form arms nothing there; no label was opened for the corner",
            trigger=_job(
                date_conditions="1", start_times='"08:00,12:00"', must_complete_times='"+30,+60"'
            ),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_complete_times='"+45"'),
        ),
        _row(
            surface="job_attr",
            member="must_start_times",
            facet="start-mins",
            klass=SUPPORTED,
            cite="SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset",
            effect="a single relative offset counts against start_mins and broadcasts to"
            " every start_mins tick; the vendor refuses an absolute form there, a list of"
            " offsets there is not specified and stays open, and lowering refuses both",
            trigger=_job(date_conditions="1", start_mins="0,30", must_start_times='"+7"'),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_start_times='"+45"'),
        ),
        _row(
            surface="job_attr",
            member="must_complete_times",
            facet="start-mins",
            klass=SUPPORTED,
            cite="SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset",
            effect="a single relative offset counts against start_mins and broadcasts to"
            " every start_mins tick; the vendor refuses an absolute form there, a list of"
            " offsets there is not specified and stays open, and lowering refuses both",
            trigger=_job(date_conditions="1", start_mins="0,30", must_complete_times='"+7"'),
            quiet=_job(date_conditions="1", start_times='"08:00"', must_complete_times='"+45"'),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="machine",
            klass=SUPPORTED,
            cite="DL-49, DL-52",
            effect="names the machine the job runs on; the resolver refuses a foreign one"
            "; inert on a BOX (SEM-10)",
            trigger=BASE_JIL,
            quiet=_job(machine=None),
        ),
        _row(
            surface="job_attr",
            member="owner",
            klass=REFUSED,
            cite="runner_preflight._owner_preflight",
            effect="an owner other than the invoking user is refused at preflight: there is"
            " no setuid; inert on a BOX (SEM-10)",
            trigger=_job(owner="someone_else"),
        ),
        _row(
            surface="job_attr",
            member="profile",
            klass=SUPPORTED,
            cite="runner_adapters._build_run_spec, DL-492",
            effect="sourced after the site profile and before the command; failure exits the script;"
            " inert on a BOX (SEM-10)",
            trigger=_job(profile="pyproject.toml"),
        ),
        _row(
            surface="job_attr",
            member="std_out_file",
            klass=SUPPORTED,
            cite="runner_environment.resolve_streams, DL-447",
            effect="explicit stdout uses the configured default mode (DL-492); > truncates before each launch,"
            " >> appends (DL-460); inert"
            " on a BOX (SEM-10); $VAR and ${VAR} resolve once before profile execution",
            trigger=_job(std_out_file="/tmp/out.log"),
        ),
        _row(
            surface="job_attr",
            member="std_err_file",
            klass=SUPPORTED,
            cite="runner_environment.resolve_streams, DL-447",
            effect="explicit stderr uses the configured default mode (DL-492); > truncates before each launch,"
            " >> appends (DL-460); inert"
            " on a BOX (SEM-10); $VAR and ${VAR} resolve once before profile execution",
            trigger=_job(std_err_file="/tmp/err.log"),
        ),
        _row(
            surface="job_attr",
            member="std_in_file",
            klass=SUPPORTED,
            cite="runner_adapters._build_run_spec",
            effect="the child reads stdin from here instead of /dev/null; inert on a BOX (SEM-10);"
            " $VAR and ${VAR} resolve once before profile execution (DL-447)",
            trigger=_job(std_in_file="/tmp/in.txt"),
        ),
        _row(
            surface="job_attr",
            member="envvars",
            klass=REFUSED,
            cite="runner_preflight._execution_input_preflight, DL-240",
            effect="carried verbatim; never applied; real execution refuses it at"
            " preflight; rehearse and compile are unaffected; inert on a BOX (SEM-10)",
            trigger=_job(envvars="A=1"),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="profile",
            facet="sourcing-failure",
            klass=PROVISIONAL,
            cite="runner_adapters._build_run_spec",
            label="E5",
            sites=(
                "runner_adapters.LocalCommandAdapter#1",
                "runner_adapters._build_run_spec#1",
            ),
            effect="a failing site or job profile exits the whole script with its status (DL-492); vendor parity pending",
            trigger=_job(profile="pyproject.toml"),
            quiet=_job(),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="condition",
            klass=SUPPORTED,
            cite="SEM-02, SEM-08",
            effect="the start gate: the job starts on the edge where its condition becomes true",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", condition="s(J1)"
            ),
        ),
        _row(
            surface="job_attr",
            member="box_success",
            klass=SUPPORTED,
            cite="SEM-12",
            effect="overrides a box's success verdict, evaluated on every member transition"
            " while the box is RUNNING, so an internal reference can finish the box early",
            trigger=_job(
                BOX_BLOCK,
                box_name="BOX0",
                job_type="b",
                command=None,
                machine=None,
                box_success="s(J1)",
            ),
        ),
        _row(
            surface="job_attr",
            member="box_failure",
            klass=SUPPORTED,
            cite="SEM-12",
            effect="overrides a box's failure verdict, evaluated on every member transition"
            " while the box is RUNNING; DECLARING it suppresses the matching default fold,"
            " so an override that never becomes true leaves the box RUNNING (SEM-12)",
            trigger=_job(
                BOX_BLOCK,
                box_name="BOX0",
                job_type="b",
                command=None,
                machine=None,
                box_failure="f(J1)",
            ),
        ),
        _row(
            surface="job_attr",
            member="max_exit_success",
            klass=SUPPORTED,
            cite="SEM-09, DL-33",
            effect="shifts the SUCCESS/FAILURE boundary: exit codes up to it are a success",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", max_exit_success="2"
            ),
        ),
        _row(
            surface="job_attr",
            member="success_codes",
            klass=SUPPORTED,
            cite="SEM-09, DL-33",
            effect="the explicit success set; with no fail_codes beside it, it alone decides"
            " the verdict",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", success_codes="0,3-5"
            ),
        ),
        _row(
            surface="job_attr",
            member="fail_codes",
            klass=SUPPORTED,
            cite="SEM-09, DL-33",
            effect="the explicit failure set; present, it is the only verdict source (Q7, DL-58)",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", fail_codes="1,9"
            ),
        ),
        _row(
            surface="job_attr",
            member="term_run_time",
            klass=SUPPORTED,
            cite="dossier ss5, oracle.Oracle._arm_term_run_time",
            effect="new source accepts 0..527040 minutes (DL-469); arms a timer that TERMINATEs the run after n minutes"
            "; zero means no limit and arms no timer (DL-241)",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", term_run_time="10"
            ),
        ),
        _row(
            surface="job_attr",
            member="n_retrys",
            klass=PASSTHROUGH,
            cite="DL-485",
            effect="live CMD jobs retry failing exits inside their live run; play and rehearse"
            " do not retry; CMD counts do not warn",
            trigger=_job("insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", n_retrys="2"),
        ),
        *(
            _row(
                surface="job_attr",
                member="n_retrys",
                facet=kind,
                klass=PASSTHROUGH,
                cite="DL-469",
                effect="counts 1..20 warn without retrying; zero stays quiet",
                trigger=_job(n_retrys="1", **execution),
                quiet=_job(n_retrys="0", **execution),
            )
            for kind, execution in (
                ("box", {"job_type": "b", "command": None}),
                ("fw", _FW_JOB),
            )
        ),
        _row(
            surface="job_attr",
            member="auto_hold",
            klass=SUPPORTED,
            cite="dossier ss5",
            effect="the member enters ON_HOLD when its box starts, instead of starting with it",
            trigger=_job("insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", auto_hold="1"),
        ),
        _row(
            surface="job_attr",
            member="status",
            klass=SUPPORTED,
            cite="SEM-24, DL-561",
            effect="the definition-time status: the vendor's seven values; an out-of-band"
            " state seeds a flag, a run state seeds the status with no run",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", status="ON_HOLD"
            ),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="run_window",
            facet="equal-endpoints",
            klass=PROVISIONAL,
            cite="SEM-33, oracle.Oracle._window_side",
            effect="a window whose endpoints are equal ADMITS that one instant --"
            " `lo <= now <= hi` is inclusive at both ends, so the window is not empty"
            " and not all day; the pin is undocumented and no label was opened for it",
            trigger=_job(date_conditions="1", days_of_week="all", run_window='"09:00-09:00"'),
            quiet=_job(date_conditions="1", days_of_week="all", run_window='"09:00-10:00"'),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            facet="midpoint-tie",
            klass=PROVISIONAL,
            cite="SEM-33, oracle.Oracle._window_side",
            effect="a start exactly halfway between the previous close and the next"
            " opening DEFERS to the opening rather than dropping; the tie is"
            " undocumented and no label was opened for it",
            trigger=_job(date_conditions="1", days_of_week="all", run_window='"09:00-10:00"'),
            quiet=_job(date_conditions="1", days_of_week="all", run_window='"06:00-07:00"'),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            facet="box-start-defer",
            klass=PROVISIONAL,
            cite="SEM-33, DL-246, oracle.Oracle._window_pass",
            effect="the STARTJOB a box start defers to the next window opening is a start"
            " attempt with a schedule tick's standing, through the normal gates; how it"
            " composes with the member's own start_times is undocumented, at most one start"
            " per box run still holds, and no label was opened for it",
            trigger=_job(
                BOX_BLOCK,
                box_name="BOX0",
                date_conditions="1",
                days_of_week="all",
                run_window='"09:00-10:00"',
            ),
            quiet=_job(BOX_BLOCK, box_name="BOX0"),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            facet="dst-change",
            klass=SUPPORTED,
            cite="SEM-33, DL-249, oracle_schedule._window_span",
            effect="near a one-hour DST change at 02:00 local the window's endpoints follow"
            " the vendor's rules: in spring an opening in the missing hour moves to 03:00"
            " and a close in it keeps the window's length; in fall an opening in the"
            " repeated hour takes the standard-time pass and a close takes the"
            " daylight-time pass unless the opening is in that hour too",
            trigger=_job(
                date_conditions="1",
                days_of_week="all",
                run_window='"01:00-02:30"',
                timezone="America/New_York",
            ),
            quiet=_job(
                date_conditions="1", days_of_week="all", run_window='"01:00-02:30"', timezone="UTC"
            ),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            facet="dst-both-in-hour",
            klass=PROVISIONAL,
            cite="SEM-33, DL-249, oracle_schedule._window_span",
            effect="when both endpoints fall in the hour a DST change touches, two readings"
            " are pinned: in fall the close follows the opening into the second,"
            " standard-time pass, and in spring the vendor's 'first minute after 3:00'"
            " opening is exactly 03:00; the vendor text does not settle either, and no"
            " label was opened for it",
            trigger=_job(
                date_conditions="1",
                days_of_week="all",
                run_window='"01:10-01:40"',
                timezone="America/New_York",
            ),
            quiet=_job(
                date_conditions="1", days_of_week="all", run_window='"01:10-01:40"', timezone="UTC"
            ),
        ),
        _row(
            surface="job_attr",
            member="run_window",
            facet="dst-other-shape",
            klass=PROVISIONAL,
            cite="SEM-33, DL-249, oracle.Oracle._window_side",
            effect="a DST change of another shape (a half-hour change, a change at another"
            " hour) keeps the wall-time comparison: the vendor's endpoint rules are"
            " unverified there, and no label was opened for it",
            trigger=_job(
                date_conditions="1",
                days_of_week="all",
                run_window='"01:00-02:30"',
                timezone="Australia/Lord_Howe",
            ),
            quiet=_job(
                date_conditions="1", days_of_week="all", run_window='"01:00-02:30"', timezone="UTC"
            ),
        ),
        _row(
            surface="job_attr",
            member="watch_file",
            facet="stat-error",
            klass=PROVISIONAL,
            cite="runner-design ss6, runner_adapters.FileWatcherAdapter",
            effect="EVERY stat error reads as the file being absent -- a permission"
            " denial is not told apart from a missing file -- and the watch resets its"
            " stable count and keeps polling; no label was opened for it",
            trigger=_job(job_type="f", command=None, watch_file="/nonexistent/dir/watched"),
            quiet=_job(**_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="resources",
            facet="duplicate",
            klass=REFUSED,
            cite="runner_preflight._resource_preflight, DL-50",
            effect="a job naming one resource twice is refused at preflight as ambiguous"
            " demand; a direct oracle caller instead SUMS the quantities and takes the"
            " most restrictive release policy",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1) AND (R0, QUANTITY=2)"),
            quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
        ),
        _row(
            surface="job_attr",
            member="condition",
            facet="queued-no-recheck",
            klass=SUPPORTED,
            cite="DL-50, DL-257, oracle.Oracle._queued_recheck",
            effect="Qr6 decided: the owner's default with a switch. A job admitted out of"
            " QUE_WAIT does not re-evaluate its condition, the vendor's"
            " EvaluateQueuedJobStarts=0; the vendor default is 1, which re-evaluates the"
            " starting conditions other than the day's date check (DL-250). queued-recheck"
            " selects 1 or 2 (DL-257)",
            trigger=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0",
                condition="s(J1)",
                job_load="1",
                priority="1",
            ),
            quiet=_job(
                "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0", condition="s(J1)"
            ),
        ),
        _row(
            surface="job_attr",
            member="box_success",
            facet="iced-member",
            revision=2,
            klass=PROVISIONAL,
            cite="SEM-12, SEM-20, DL-285, SEM-11",
            label="Q6",
            protocol="Q6",
            effect="an iced member is read as satisfied inside box_success, the same way"
            " it is read inside an ordinary condition; an ice on a member that has not"
            " run in its RUNNING box is itself a completion moment, so such a box_success"
            " fires on the ice (DL-285), and so does a box start that leaves no member in"
            " the run (SEM-11)",
            trigger=_job(
                BOX_BLOCK,
                box_name="BOX0",
                job_type="b",
                command=None,
                machine=None,
                box_success="s(J1)",
            ),
            quiet=_job(BOX_BLOCK, box_name="BOX0", job_type="b", command=None, machine=None),
        ),
    )
    + (
        _row(
            surface="job_attr",
            member="box_name",
            klass=SUPPORTED,
            cite="SEM-11",
            effect="names the box this job is a member of; the box's start starts the member",
            trigger=_job(BOX_BLOCK, box_name="BOX0"),
        ),
        _row(
            surface="job_attr",
            member="box_terminator",
            revision=2,
            klass=SUPPORTED,
            cite="SEM-14",
            effect="this member ending FAILURE terminates the whole box, and so does ending"
            " TERMINATED under box-terminator-on-terminated=true, the default",
            trigger=_job(BOX_BLOCK, box_name="BOX0", box_terminator="1"),
        ),
        _row(
            surface="job_attr",
            member="job_terminator",
            klass=SUPPORTED,
            cite="SEM-14",
            effect="this member is terminated when its box fails",
            trigger=_job(BOX_BLOCK, box_name="BOX0", job_terminator="1"),
        ),
        _row(
            surface="job_attr",
            member="job_type",
            klass=SUPPORTED,
            cite="SEM-10",
            effect="selects the modelled job kind: CMD, BOX or FW",
            trigger=BASE_JIL,
            quiet=GLOBAL_JIL,
        ),
        _row(
            surface="job_attr",
            member="command",
            klass=SUPPORTED,
            cite="runner-design ss6",
            effect="the shell command the CMD adapter spawns, passed to /bin/sh verbatim",
            trigger=BASE_JIL,
            quiet=_job(**_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="watch_file",
            klass=SUPPORTED,
            cite="runner-design ss6, ss8a, DL-258",
            effect="the exact path or final-component * or ? pattern an FW job polls;"
            " any one qualifying match can complete it under runner-design ss6:"
            " exact paths without sampled history use size-only stability, wildcards and"
            " sampled runs use five-field samples per pathname and file identity (DL-461, DL-467)",
            trigger=_job(**_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="watch_interval",
            klass=SUPPORTED,
            cite="runner-design ss6",
            effect="the poll interval of an FW job, in seconds",
            trigger=_job(watch_interval="30", **_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="watch_interval",
            facet="default",
            klass=PROVISIONAL,
            cite="runner_adapters.FileWatcherAdapter",
            label="E6",
            sites=("runner_adapters.FileWatcherAdapter.__init__#1",),
            effect="an FW job with no watch_interval uses engine.fw_default_interval_s, default 60; an in-flight watch retains its interval until restart (DL-469)",
            trigger=_job(**_FW_JOB),
            quiet=_job(watch_interval="30", **_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="watch_file_min_size",
            klass=SUPPORTED,
            cite="runner-design ss6",
            effect="the minimum size any one matching file must reach before the FW job completes",
            trigger=_job(watch_file_min_size="1024", **_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="watch_file_min_size",
            facet="steady-size",
            klass=PROVISIONAL,
            cite="runner_adapters.FileWatcherAdapter",
            label="E6",
            sites=("runner_adapters.FileWatcherAdapter#1",),
            effect="two qualifying polls must agree on size for an exact path without sampled history,"
            " or on device, inode, size, mtime_ns and ctime_ns per pathname for wildcards and sampled"
            " runs; replacement or disappearance resets that pathname's count (DL-461, DL-467)",
            trigger=_job(watch_file_min_size="1024", **_FW_JOB),
            quiet=_job(**_FW_JOB),
        ),
        _row(
            surface="job_attr",
            member="date_conditions",
            klass=SUPPORTED,
            cite="SEM-30",
            effect="the master switch: the time cluster is honoured only when it is truthy",
            trigger=_job(date_conditions="1", days_of_week="all"),
        ),
        _row(
            surface="job_attr",
            member="resources",
            klass=SUPPORTED,
            cite="DL-21, DL-50, DL-255",
            effect="the resource groups a start must satisfy before it may run; a job"
            " with a positive priority that waits on any of them blocks every lower"
            " positive priority naming any of them, a forced start included, and holds"
            " no load while it waits",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
        ),
        _row(
            surface="job_attr",
            member="QUANTITY",
            klass=SUPPORTED,
            cite="DL-21, DL-50",
            effect="the units one resources group demands; a group without it is refused",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=2)"),
        ),
        _row(
            surface="job_attr",
            member="FREE",
            klass=SUPPORTED,
            cite="DL-50",
            effect="overrides the resource's release default for this one request",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1, FREE=Y)"),
        ),
    )
)


# --------------------------------------------- machine / resource / xinst / global

_ANY_ATTR_EFFECT = "other {kind} attributes are carried; known-unsupported warns unless empty or description (DL-466)"

MACHINE_ATTR_ROWS: tuple[Row, ...] = (
    _row(
        surface="machine_attr",
        member="type",
        klass=SUPPORTED,
        cite="DL-49",
        effect="selects the resolver's machine kind: a, r, n or v",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="machine_attr",
        member="node_name",
        klass=SUPPORTED,
        cite="DL-49, DL-52",
        effect="the host an agent or real machine resolves to",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="machine_attr",
        member="machine",
        klass=SUPPORTED,
        cite="DL-49",
        effect="opens one pool member inside a virtual machine",
        trigger=_estate(
            "insert_machine: M0\ntype: v\nmachine: A1\nmachine: A2",
            "insert_machine: A1\ntype: a\nnode_name: localhost",
            "insert_machine: A2\ntype: a\nnode_name: localhost",
            JOB_BLOCK,
        ),
    ),
    _row(
        surface="machine_attr",
        member="max_load",
        klass=SUPPORTED,
        cite="DL-50",
        effect="sizes the machine's load bucket; an absent one is AutoSys's unlimited default",
        trigger=_estate(
            "insert_machine: M0\ntype: a\nnode_name: localhost\nmax_load: 10", JOB_BLOCK
        ),
    ),
    _row(
        surface="machine_attr",
        member="max_load",
        facet="pool",
        klass=PROVISIONAL,
        cite="DL-49, DL-466, lint.rule_known_unsupported",
        label="Qr3",
        sites=("lint.rule_known_unsupported#1",),
        effect="a pool machine carries no load throttle; known-unsupported names max_load (DL-466)",
        trigger=_estate(
            "insert_machine: M0\ntype: v\nmachine: A1\nmax_load: 5",
            "insert_machine: A1\ntype: a\nnode_name: localhost",
            LOADED_JOB_BLOCK,
        ),
        quiet=_estate(
            "insert_machine: M0\ntype: a\nnode_name: localhost\nmax_load: 5", LOADED_JOB_BLOCK
        ),
    ),
    _row(
        surface="machine_attr",
        member="factor",
        klass=PASSTHROUGH,
        cite="DL-49",
        effect="the per-member load factor is carried; known-unsupported warns (DL-466)",
        trigger=_estate(
            "insert_machine: M0\ntype: v\nmachine: A1\nfactor: 1.0",
            "insert_machine: A1\ntype: a\nnode_name: localhost",
            JOB_BLOCK,
        ),
    ),
    _row(
        surface="machine_attr",
        member="*",
        klass=PASSTHROUGH,
        cite="ir._Lowerer._lower_machine, DL-28",
        effect=_ANY_ATTR_EFFECT.format(kind="machine"),
        trigger=_estate(
            "insert_machine: M0\ntype: a\nnode_name: localhost\nopsys: unix", JOB_BLOCK
        ),
    ),
)

RESOURCE_ATTR_ROWS: tuple[Row, ...] = (
    _row(
        surface="resource_attr",
        member="res_type",
        klass=SUPPORTED,
        cite="DL-50",
        effect="sets the resource's default release: R renewable, D depletable, T threshold",
        trigger=_stmt(RESOURCE_BLOCK),
    ),
    _row(
        surface="resource_attr",
        member="res_type",
        facet="absent",
        klass=SUPPORTED,
        cite="DL-50, capacity.resource_type",
        effect="a resource with no res_type reads as renewable",
        trigger=_stmt("insert_resource: R0\namount: 4"),
        quiet=_stmt(RESOURCE_BLOCK),
    ),
    _row(
        surface="resource_attr",
        member="res_type",
        facet="unknown",
        klass=REFUSED,
        cite="runner_preflight._resource_preflight, DL-50",
        effect="a res_type outside R/D/T has unknown release semantics and refuses the run",
        trigger=_job("insert_resource: R0\nres_type: Z\namount: 4", resources="(R0, QUANTITY=1)"),
        quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
    ),
    _row(
        surface="resource_attr",
        member="amount",
        klass=SUPPORTED,
        cite="DL-50",
        effect="sizes the resource's semaphore bucket",
        trigger=_stmt(RESOURCE_BLOCK),
    ),
    _row(
        surface="resource_attr",
        member="amount",
        facet="absent",
        klass=REFUSED,
        cite="runner_preflight._resource_preflight, DL-50",
        effect="an unsized resource a job requires refuses the run; the semaphore cannot be sized",
        trigger=_job("insert_resource: R0\nres_type: R", resources="(R0, QUANTITY=1)"),
        quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
    ),
    _row(
        surface="resource_attr",
        member="*",
        klass=PASSTHROUGH,
        cite="ir._Lowerer._lower_resource, DL-28",
        effect=_ANY_ATTR_EFFECT.format(kind="resource"),
        trigger=_stmt(RESOURCE_BLOCK + "\nsite_tag: spare"),
    ),
)

XINST_ATTR_ROWS: tuple[Row, ...] = (
    _row(
        surface="xinst_attr",
        member="xtype",
        klass=SUPPORTED,
        cite="SEM-07, DL-28",
        effect="the external instance's type; a definition without it is refused",
        trigger=_stmt("insert_xinst: X0\nxtype: a"),
    ),
    _row(
        surface="xinst_attr",
        member="*",
        klass=PASSTHROUGH,
        cite="ir._Lowerer._lower_xinst, DL-28",
        effect=_ANY_ATTR_EFFECT.format(kind="external-instance"),
        trigger=_stmt("insert_xinst: X0\nxtype: a\nxmachine: other_host"),
    ),
)

GLOBAL_ATTR_ROWS: tuple[Row, ...] = (
    _row(
        surface="global_attr",
        member="value",
        klass=SUPPORTED,
        cite="SEM-08",
        effect="the global's declared value, unquoted, as value() comparands read it",
        trigger=_stmt("insert_global: G0\nvalue: 0"),
    ),
)


# ------------------------------------------------------------- calendar_attr

CALENDAR_ATTR_ROWS: tuple[Row, ...] = (
    _row(
        surface="calendar_attr",
        member="description",
        klass=PASSTHROUGH,
        cite="SEM-36",
        effect="descriptive metadata stays quiet on every record kind (DL-466)",
        trigger=_cal("condition: DAILY", "description: quarter ends"),
    ),
    _row(
        surface="calendar_attr",
        member="workday",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="the weekday mask every workday-scoped token and W/P walk counts in",
        trigger=_cal("condition: DAILY", "workday: xxxxx.."),
    ),
    _row(
        surface="calendar_attr",
        member="non_workday",
        klass=SUPPORTED,
        cite="SEM-36, SEM-38",
        effect="what happens to a generated day that is not a workday: filter or replacement",
        trigger=_cal("condition: DAILY", "non_workday: O"),
    ),
    _row(
        surface="calendar_attr",
        member="holiday",
        klass=SUPPORTED,
        cite="SEM-36, SEM-38",
        effect="what happens to a generated day that is a holiday; it governs holcal"
        " dates outright",
        trigger=_cal("condition: DAILY", "holiday: S"),
    ),
    _row(
        surface="calendar_attr",
        member="holcal",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="names the standard calendar whose days are this calendar's holidays",
        trigger=_cal("condition: DAILY", holcal=True),
    ),
    _row(
        surface="calendar_attr",
        member="cyccal",
        klass=SUPPORTED,
        cite="SEM-36, SEM-39",
        effect="names the cycle whose periods the cycle-scoped tokens count in",
        trigger=_cal("condition: DAILY", cyccal=True),
    ),
    _row(
        surface="calendar_attr",
        member="adjust",
        klass=SUPPORTED,
        cite="SEM-36, SEM-38",
        effect="a uniform blind day shift applied to every surviving day; the documented"
        " range is -9..+9 and anything outside it refuses the calendar",
        trigger=_cal("condition: DAILY", "adjust: 1"),
    ),
) + (
    _row(
        surface="calendar_attr",
        member="condition",
        klass=SUPPORTED,
        cite="SEM-37, DL-57",
        effect="one date-condition rule; the rules of a calendar union into its day set",
        trigger=_cal("condition: DAILY"),
    ),
    _row(
        surface="calendar_attr",
        member="start_date",
        klass=SUPPORTED,
        cite="SEM-39",
        effect="opens one cycle period; it pairs positionally with the end_date after it",
        trigger=_stmt("cycle: CY0\nstart_date: 01/01/2026\nend_date: 03/31/2026"),
    ),
    _row(
        surface="calendar_attr",
        member="end_date",
        klass=SUPPORTED,
        cite="SEM-39",
        effect="closes the cycle period its preceding start_date opened",
        trigger=_stmt("cycle: CY0\nstart_date: 01/01/2026\nend_date: 03/31/2026"),
    ),
    _row(
        surface="calendar_attr",
        member="adjust",
        facet="with-replacement",
        klass=PROVISIONAL,
        cite="SEM-38, DL-59",
        label="Q8b",
        sites=("autocal.compile_calendar#1",),
        protocol="Q8b",
        effect="disposition replaces first, then the blind adjust shifts every survivor",
        trigger=_cal("condition: DAILY", "adjust: 1", "non_workday: N"),
        quiet=_cal("condition: DAILY", "adjust: 1"),
    ),
    _row(
        surface="calendar_attr",
        member="workday",
        facet="absent",
        klass=SUPPORTED,
        cite="SEM-36, autocal.compile_calendar",
        effect="an absent or blank workday is Monday to Friday",
        trigger=_cal("condition: DAILY"),
        quiet=_cal("condition: DAILY", "workday: all"),
    ),
    _row(
        surface="calendar_attr",
        member="non_workday",
        facet="absent",
        klass=SUPPORTED,
        cite="SEM-38, autocal.CompiledCalendar._dispose",
        effect="with no non_workday action a generated day is kept exactly as it falls",
        trigger=_cal("condition: DAILY"),
        quiet=_cal("condition: DAILY", "non_workday: O"),
    ),
    _row(
        surface="calendar_attr",
        member="holiday",
        facet="absent",
        klass=SUPPORTED,
        cite="SEM-38, DL-58, DL-244, autocal.CompiledCalendar._dispose",
        effect="with no holiday action a holcal date gets no treatment of its own: it"
        " falls through to the non_workday branch, which treats it as a non-workday"
        " regardless of its own weekday, so a holiday ON a workday is governed by the"
        " non_workday action exactly like a weekend non-workday would be",
        trigger=_cal("condition: DAILY", holcal=True),
        quiet=_cal("condition: DAILY", "holiday: S", holcal=True),
    ),
    _row(
        surface="calendar_attr",
        member="adjust",
        facet="absent",
        klass=SUPPORTED,
        cite="SEM-36, autocal.compile_calendar",
        effect="an absent or blank adjust is zero: no day is shifted",
        trigger=_cal("condition: DAILY"),
        quiet=_cal("condition: DAILY", "adjust: 1"),
    ),
    _row(
        surface="calendar_attr",
        member="workday",
        facet="all",
        klass=SUPPORTED,
        cite="SEM-36, DL-60",
        effect="the observed `all` serialization makes every day a workday",
        trigger=_cal("condition: DAILY", "workday: all"),
        quiet=_cal("condition: DAILY"),
    ),
    _row(
        surface="calendar_attr",
        member="workday",
        facet="mask",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="the positional seven-character mask reads Monday first",
        trigger=_cal("condition: DAILY", "workday: xxxxx.."),
        quiet=_cal("condition: DAILY"),
    ),
    _row(
        surface="calendar_attr",
        member="workday",
        facet="codes",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="the comma list of day codes is the third accepted serialization",
        trigger=_cal("condition: DAILY", "workday: mo,tu,we,th,fr"),
        quiet=_cal("condition: DAILY"),
    ),
)


# --------------------------------------------------------- value-alternative surfaces

VALUE_ROWS: tuple[Row, ...] = (
    _rows(
        "job_type",
        ("b", "box", "c", "cmd", "f", "fw"),
        klass=SUPPORTED,
        cite="SEM-10",
        effect="the {member} spelling selects its modelled job kind",
        trigger=lambda m: (
            _job(job_type=m, command=None, machine=None)
            if m in ("b", "box")
            else _job(job_type=m, command=None, watch_file="/tmp/watched")
            if m in ("f", "fw")
            else _job(job_type=m)
        ),
        quiet=GLOBAL_JIL,
    )
    + _rows(
        "bool_spelling",
        ("0", "1", "false", "n", "no", "true", "y", "yes"),
        klass=SUPPORTED,
        cite="ir._Lowerer._bool_attr",
        effect="{member} is accepted as a boolean attribute value, case-insensitively",
        trigger=lambda m: _job(date_conditions=m, days_of_week="all"),
    )
    + _rows(
        "day_token",
        (
            "all",
            "fr",
            "friday",
            "mo",
            "monday",
            "sa",
            "saturday",
            "su",
            "sunday",
            "th",
            "thursday",
            "tu",
            "tuesday",
            "we",
            "wednesday",
        ),
        klass=SUPPORTED,
        cite="SEM-30, ir._Lowerer._days_of_week",
        effect="{member} is accepted in days_of_week and folds to its two-letter token",
        trigger=lambda m: _job(date_conditions="1", days_of_week=m),
    )
    + _rows(
        "initial_status",
        ("INACTIVE", "ON_HOLD", "ON_ICE", "ON_NOEXEC"),
        klass=SUPPORTED,
        cite="SEM-24",
        effect="{member} at definition time is modelled: an INACTIVE row, flagged for an"
        " out-of-band value",
        trigger=lambda m: _job(status=m),
    )
    + _rows(
        "initial_status",
        ("SUCCESS", "FAILURE", "TERMINATED"),
        klass=SUPPORTED,
        cite="SEM-24, DL-561",
        effect="{member} at definition time makes the row in that status with no run and no"
        " times; the seed wakes nothing",
        trigger=lambda m: _job(status=m),
    )
    + tuple(
        _row(
            surface="machine_type",
            member=member,
            klass=SUPPORTED,
            cite="DL-49",
            effect=f"machine type {member} resolves to a host the DL-52 identity rules compare",
            trigger=_machine_estate(member),
            # every estate states SOME type, so the quiet fixture states another
            quiet=_machine_estate("a" if member == "n" else "n"),
        )
        for member in ("a", "n", "r", "v")
    )
    + (
        _row(
            surface="machine_type",
            member="v",
            facet="load-throttle",
            klass=PROVISIONAL,
            cite="DL-49, ir.MachineIR.max_load_units",
            label="Qr3",
            sites=("ir.MachineIR.max_load_units#1",),
            effect="a virtual machine carries no machine-load throttle of its own",
            trigger=_estate(
                "insert_machine: M0\ntype: v\nmachine: A1\nmax_load: 5",
                "insert_machine: A1\ntype: a\nnode_name: localhost",
                LOADED_JOB_BLOCK,
            ),
            quiet=_estate(
                "insert_machine: M0\ntype: a\nnode_name: localhost\nmax_load: 5",
                LOADED_JOB_BLOCK,
            ),
        ),
    )
    + _rows(
        "res_type",
        ("D", "R", "T"),
        klass=SUPPORTED,
        cite="DL-50",
        effect="res_type {member} sets the bucket's default release behaviour",
        trigger=lambda m: _job(
            f"insert_resource: R0\nres_type: {m}\namount: 4", resources="(R0, QUANTITY=1)"
        ),
    )
    + _rows(
        "free_code",
        ("A", "N", "Y"),
        klass=SUPPORTED,
        cite="DL-50",
        effect="FREE={member} overrides the resource's release default for one request",
        trigger=lambda m: _job(RESOURCE_BLOCK, resources=f"(R0, QUANTITY=1, FREE={m})"),
    )
    + _rows(
        "free_code",
        ("A", "Y"),
        facet="depletable",
        klass=REFUSED,
        cite="runner_preflight._resource_preflight, DL-287",
        effect="FREE={member} on a depletable is refused at preflight: the vendor documents"
        " FREE for renewables only, and its effect there is open (Q12). FREE=N on a"
        " depletable runs; an oracle-direct caller is not refused",
        trigger=lambda m: _job(DEPLETABLE_BLOCK, resources=f"(R0, QUANTITY=1, FREE={m})"),
        quiet=_job(DEPLETABLE_BLOCK, resources="(R0, QUANTITY=1, FREE=N)"),
    )
    + _rows(
        "release_policy",
        ("completion", "never", "success"),
        klass=SUPPORTED,
        cite="DL-50, capacity.release_policy",
        effect="units are released on {member}",
        trigger=lambda m: _job(
            RESOURCE_BLOCK,
            resources="(R0, QUANTITY=1, FREE=%s)"
            % {"completion": "A", "never": "N", "success": "Y"}[m],
        ),
    )
    + (
        _row(
            surface="release_policy",
            member="success",
            facet="free-absent",
            klass=SUPPORTED,
            cite="DL-50, DL-256, capacity.release_policy",
            effect="Qr1 decided: the vendor default with a switch. A renewable request with no"
            " FREE frees on SUCCESS only, the documented default Y, and holds its units"
            " after FAILURE or TERMINATED until RELEASE_RESOURCE or the job's next run;"
            " renewable-free=A selects free on every completion (DL-256)",
            trigger=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
            quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1, FREE=A)"),
        ),
    )
)


# ------------------------------------------------------------------ conditions

#: Four rule nodes appear in EVERY parse (`start`, `expr`, `atom_or_group`,
#: `atom`), so no non-empty condition can be their quiet fixture; they fall
#: back to the no-condition base, where nothing parses and nothing is seen.
#: Every other row names a condition that discriminates.
COND_ROWS: tuple[Row, ...] = (
    (
        _row(
            surface="cond_rule",
            member="start",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="the whole condition expression is one parse",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_rule",
            member="expr",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="an expression, flat left-to-right over & and |",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_rule",
            member="atom_or_group",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="an atom or a parenthesised expression",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_rule",
            member="atom",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="one of the three atom kinds",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_rule",
            member="op",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="the operator between two operands",
            trigger="s(J1) & f(J2)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="status_atom",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="a job-status test, optionally qualified by a lookback",
            trigger="s(J1)",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_rule",
            member="exitcode_atom",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="an exit-code comparison against a job's last run",
            trigger="e(J1)=0",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="global_atom",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="a global-variable comparison",
            trigger="v(G0)=1",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="job_ref",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="a job name, with an optional cross-instance suffix",
            trigger="s(J1)",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_rule",
            member="lookback",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="the SEM-04 lookback qualifier on an atom",
            trigger="s(J1,1.30)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="global_name",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="the global variable's name",
            trigger="v(G0)=1",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="global_value",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="the comparand, quoted or bare",
            trigger="v(G0)=1",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="binop",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="two operands joined by one operator",
            trigger="s(J1) & f(J2)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_rule",
            member="paren",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03",
            effect="an explicitly grouped subexpression",
            trigger="(s(J1))",
            quiet="s(J1)",
        ),
    )
    + (
        _row(
            surface="cond_terminal",
            member="STATUS_KW=success",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=success and the transformer gives it its"
            " SEM meaning",
            trigger="success(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=failure",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=failure and the transformer gives it its"
            " SEM meaning",
            trigger="failure(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=done",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=done and the transformer gives it its SEM meaning",
            trigger="done(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=terminated",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=terminated and the transformer gives it its"
            " SEM meaning",
            trigger="terminated(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=notrunning",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=notrunning and the transformer gives it its"
            " SEM meaning",
            trigger="notrunning(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=s",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=s and the transformer gives it its SEM meaning",
            trigger="s(J1)",
            quiet="f(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=f",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=f and the transformer gives it its SEM meaning",
            trigger="f(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=d",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=d and the transformer gives it its SEM meaning",
            trigger="d(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=t",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=t and the transformer gives it its SEM meaning",
            trigger="t(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="STATUS_KW=n",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes STATUS_KW=n and the transformer gives it its SEM meaning",
            trigger="n(J1)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="EXITCODE_KW=exitcode",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes EXITCODE_KW=exitcode and the transformer gives it its"
            " SEM meaning",
            trigger="exitcode(J1)=0",
            quiet="e(J1)=0",
        ),
        _row(
            surface="cond_terminal",
            member="EXITCODE_KW=e",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes EXITCODE_KW=e and the transformer gives it its SEM meaning",
            trigger="e(J1)=0",
            quiet="exitcode(J1)=0",
        ),
        _row(
            surface="cond_terminal",
            member="VALUE_KW=value",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes VALUE_KW=value and the transformer gives it its SEM meaning",
            trigger="value(G0)=1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="VALUE_KW=v",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes VALUE_KW=v and the transformer gives it its SEM meaning",
            trigger="v(G0)=1",
            quiet="value(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="JOB_NAME",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=r"(?:[^\s(),^&|:\\]|\\:)+",
            effect="a job name: any run of characters except whitespace, parentheses, comma,"
            " caret, the operators and a bare colon; a colon inside a name is escaped",
            trigger="s(J1)",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="INSTANCE_NAME",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern="[A-Za-z0-9_#@$]+",
            effect="a cross-instance suffix: letters, digits, underscore, hash, at or dollar",
            trigger="s(J1^PROD)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="LOOKBACK_TOKEN",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=r"\d{1,4}(\.\d{1,2}|\\:\d{1,2})?",
            effect="three lookback spellings: bare hours, `hhhh.mm` and `hhhh\\:mm`, with one to"
            " four hour digits and one or two minute digits; the mm RANGE is checked at"
            " lowering, not here",
            trigger="s(J1,1.30)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP==",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP== and the transformer gives it its SEM meaning",
            trigger="v(G0)=1",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP=!=",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP=!= and the transformer gives it its SEM meaning",
            trigger="v(G0)!=1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP=<",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP=< and the transformer gives it its SEM meaning",
            trigger="v(G0)<1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP=>",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP=> and the transformer gives it its SEM meaning",
            trigger="v(G0)>1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP=<=",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP=<= and the transformer gives it its SEM meaning",
            trigger="v(G0)<=1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="CMP_OP=>=",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes CMP_OP=>= and the transformer gives it its SEM meaning",
            trigger="v(G0)>=1",
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="GLOBAL_NAME",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=r"[^\s(),=<>!&|]+",
            effect="a global variable name: anything but whitespace, parentheses, comma, the"
            " comparison characters and the operators",
            trigger="v(G0)=1",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="QUOTED",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern='"[^"]*"',
            effect="a double-quoted comparand with no interior quote; the quotes are stripped"
            " from the semantic value",
            trigger='v(G0)="x"',
            quiet="v(G0)=1",
        ),
        _row(
            surface="cond_terminal",
            member="BARE_VALUE",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=r"[^\s()&|]+",
            effect="an unquoted comparand: anything but whitespace, parentheses and the operators",
            trigger="v(G0)=1",
            quiet='v(G0)="x"',
        ),
        _row(
            surface="cond_terminal",
            member="AND=&",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes AND=& and the transformer gives it its SEM meaning",
            trigger="s(J1)&f(J2)",
            quiet="s(J1)|f(J2)",
        ),
        _row(
            surface="cond_terminal",
            member="AND=and",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes AND=and and the transformer gives it its SEM meaning",
            trigger="s(J1) and f(J2)",
            quiet="s(J1)&f(J2)",
        ),
        _row(
            surface="cond_terminal",
            member="OR=|",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes OR=| and the transformer gives it its SEM meaning",
            trigger="s(J1)|f(J2)",
            quiet="s(J1)&f(J2)",
        ),
        _row(
            surface="cond_terminal",
            member="OR=or",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="the grammar lexes OR=or and the transformer gives it its SEM meaning",
            trigger="s(J1) or f(J2)",
            quiet="s(J1)|f(J2)",
        ),
        _row(
            surface="cond_terminal",
            member="INT",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern="(?:[0-9])+",
            effect="the integer an exitcode_atom compares against, ASCII digits only",
            trigger="e(J1)=0",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="WS",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern="(?:[ \t\x0c\r\n])+",
            effect="whitespace between tokens -- space, tab, form feed, carriage return"
            " or newline -- lexed and then discarded, so it is never a token",
            trigger="s(J1) & f(J2)",
            quiet="s(J1)&f(J2)",
        ),
        _row(
            surface="cond_terminal",
            member="LPAR",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="opens an atom's argument list and a parenthesised group",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_terminal",
            member="RPAR",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="closes an atom's argument list and a parenthesised group",
            trigger="s(J1)",
            quiet=None,
        ),
        _row(
            surface="cond_terminal",
            member="COMMA",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="separates a job reference from its lookback qualifier (SEM-04)",
            trigger="s(J1,1.30)",
            quiet="s(J1)",
        ),
        _row(
            surface="cond_terminal",
            member="CIRCUMFLEX",
            klass=SUPPORTED,
            cite="SEM-02, SEM-03, SEM-04",
            pattern=None,
            effect="introduces the cross-instance suffix of a job reference (SEM-07)",
            trigger="s(J1^PROD)",
            quiet="s(J1)",
        ),
    )
    + _rows(
        "lookback_kind",
        ("indefinite", "window", "zero"),
        klass=SUPPORTED,
        cite="SEM-04",
        effect="the {member} lookback shape is modelled by the oracle's atom evaluation",
        trigger=lambda m: {
            "indefinite": "s(J1,9999)",
            "window": "s(J1,1.30)",
            "zero": "s(J1,0)",
        }[m],
        quiet="s(J1)",
    )
    + _rows(
        "atom_status",
        ("DONE", "FAILURE", "NOTRUNNING", "SUCCESS", "TERMINATED"),
        klass=SUPPORTED,
        cite="SEM-02, SEM-05",
        effect="a {member} atom reads the referenced job's current recorded status",
        trigger=lambda m: f"{m.lower()}(J1)",
        quiet="v(G0)=1",
    )
    + (
        _row(
            surface="cond_rule",
            member="job_ref",
            facet="cross-instance",
            klass=SUPPORTED,
            cite="SEM-07, oracle.Oracle._atom_true",
            effect="a job^INST atom reads an instance-qualified pseudo-job that only an"
            " injected STATUS can set",
            trigger="s(J1^PROD)",
            quiet="s(J1)",
        ),
    )
)


# ------------------------------------------------------------------ calendars

_CAL_KEYWORDS: tuple[str, ...] = (
    "daily",
    "workdays",
    "weekdays",
    "fomwork",
    "eomwork",
    "fomweek",
    "eomweek",
    "fom",
    "eom",
    "cycle",
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
    "mon",
    "tue",
    "wed",
    "thu",
    "fri",
    "sat",
    "sun",
)

#: family name -> (a token of that family, its exact pattern, what the
#: pattern admits in words). The pattern is PINNED: the test holds it equal
#: to `autocal._FAMILIES`, so editing the regex fails until somebody re-reads
#: what it now accepts (DL-209). `#` counts from the start, `M` from the end,
#: `X` excludes, and `L` is the last one.
_CAL_FAMILIES: dict[str, tuple[str, str, str]] = {
    # family name: (a token of that family, pattern, alternatives)
    "workd": (
        "WORKD#1",
        "workd([#m])(\\d+|l)",
        "the nth workday of the month, counted from the start (`#`) or the end (`M`), 1..31 or `L`",
    ),
    "weekd": (
        "WEEKD#1",
        "weekd([#mx])(\\d+|l)",
        "the nth day of the week, from the start (`#`), the end (`M`) or excluded (`X`), 1..7 or `L`",
    ),
    "wekr": (
        "WEKR1#02",
        "wekr(\\d|mon|tue|wed|thu|fri|sat|sun)([#mx])(\\d+|l)",
        "the nth week of the year with weeks starting on the anchor day, a digit 1..7"
        " (Monday..Sunday) or a day name, `#`/`M`/`X`, 1..53 or `L`; the"
        " wekr-first-week switch places week 1",
    ),
    "week_parity": ("WEEK#E", "week#([eo])", "every even (`E`) or odd (`O`) week of the year"),
    "week": (
        "WEEK#1",
        "week([#mx])(\\d+|l)",
        "the nth week of the year, `#`/`M`/`X`, 1..53 or `L`",
    ),
    "mnthd": (
        "MNTHD#1",
        "mnthd([#mx])(\\d+|l)",
        "the nth day of the month, `#`/`M`/`X`, 1..31 or `L`",
    ),
    "month_ordinal": (
        "JAN#1",
        "(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)([#m])(\\d+|l)",
        "the nth day of a named month, `#`/`M`, 1..31 or `L`",
    ),
    "day_ordinal": (
        "MON#1",
        "(mon|tue|wed|thu|fri|sat|sun)([#m])(\\d|l)",
        "the nth named weekday of the month, `#`/`M`, a SINGLE digit 1..5 or `L`",
    ),
    "cycl": (
        "CYCL#1",
        "cycl([#mx])(\\d+|l)",
        "the nth day of a cycle period, `#`/`M`/`X`, 1..365 or `L`",
    ),
    "cycp": (
        "CYCP#1",
        "cycp#(\\d+)",
        "the nth cycle period itself, 1..30; no from-end or excluded form",
    ),
    "cweek_parity": (
        "CWEEK#E",
        "cweek#([eol])",
        "every even (`E`) or odd (`O`) chunk of a period, or its last (`L`)",
    ),
    "cweek": (
        "CWEEK#2",
        "cweek([#mx])(\\d+)",
        "the nth seven-day chunk of a cycle period, `#`/`M`/`X`, 1..53; `L` belongs to the parity form",
    ),
    "cwrk": (
        "CWRK#1",
        "cwrk([#mx])(\\d+|l)",
        "the nth workday of a cycle period, `#`/`M`/`X`, 1..365 or `L`",
    ),
    "cddd": (
        "CMON#1",
        "c(mon|tue|wed|thu|fri|sat|sun)([#m])(\\d+|l)",
        "the nth named weekday of a cycle period, `#`/`M`, 1..53 or `L`",
    ),
}

#: The families whose tokens only mean anything inside a cycle's periods;
#: their calendars need a `cyccal` or `compile_calendar` refuses them.
_CYCLE_SCOPED_FAMILIES = frozenset({"cycl", "cycp", "cweek_parity", "cweek", "cwrk", "cddd"})

_DEFECTIVE_FAMILIES: dict[str, tuple[str, str, str]] = {
    "workdx": (
        "WORKDX1",
        r"workdx\d+",
        "an excluded workday ordinal whose text contradicts its month-scoped siblings",
    ),
    "cwek": (
        "CWEK#1",
        r"cwek(#(\d|l)|m\d|x\d)",
        "a cycle-week ordinal, `#`/`M`/`X` with one digit or `L`, whose definitions are"
        " garbled in the vendor's own render",
    ),
}

#: What each (category, action) pair DOES (SEM-38). The pair is the
#: behaviour, not the letter: N advances exactly one calendar day for a
#: holiday and walks to the next non-holiday workday for a non-workday, and
#: S is a no-op for a non-workday but SHIELDS a holiday from the non-workday
#: action (DL-58).
_ACTION_EFFECTS: dict[tuple[str, str], str] = {
    ("non_workday", "o"): "restrict to non-workdays: a generated day that IS a workday is dropped",
    ("non_workday", "s"): "keep the date unchanged; the day is generated as it falls",
    ("non_workday", "n"): "replace the date with the next workday that is also not a holiday",
    ("non_workday", "w"): "walk FORWARD to the next workday and use that date",
    ("non_workday", "p"): "walk BACKWARD to the previous workday and use that date",
    ("holiday", "o"): "restrict to holidays: a generated day that is not a holiday is dropped",
    ("holiday", "s"): "keep the holiday unchanged, and shield it from the non_workday action",
    ("holiday", "n"): "replace the holiday with the NEXT CALENDAR DAY, even if that day is"
    " itself a holiday or a non-workday",
    ("holiday", "w"): "walk FORWARD to the next non-holiday workday and use that date",
    ("holiday", "p"): "walk BACKWARD to the previous non-holiday workday and use that date",
}

CALENDAR_ROWS: tuple[Row, ...] = (
    _rows(
        "cal_keyword",
        _CAL_KEYWORDS,
        klass=SUPPORTED,
        cite="SEM-37",
        effect="the {member} keyword generates its documented day set",
        trigger=lambda m: _cal(f"condition: {m.upper()}", cyccal=(m == "cycle")),
    )
    + tuple(
        _row(
            surface="cal_family",
            member=member,
            klass=SUPPORTED,
            cite="SEM-37",
            pattern=pattern,
            effect=f"{words}",
            trigger=_cal(f"condition: {token}", cyccal=member in _CYCLE_SCOPED_FAMILIES),
        )
        for member, (token, pattern, words) in _CAL_FAMILIES.items()
    )
    + tuple(
        _row(
            surface="cal_family",
            member=member,
            klass=REFUSED,
            cite="autocal._parse_token, SEM-37",
            pattern=pattern,
            effect=f"{words}; refused rather than guessed, because no sane default exists",
            trigger=_cal(f"condition: {token}"),
        )
        for member, (token, pattern, words) in _DEFECTIVE_FAMILIES.items()
    )
    + (
        _row(
            surface="cal_operator",
            member="(",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="groups a subexpression",
            trigger=_cal("condition: (DAILY | MON)"),
        ),
        _row(
            surface="cal_operator",
            member=")",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="closes a grouped subexpression",
            trigger=_cal("condition: (DAILY | MON)"),
        ),
        _row(
            surface="cal_operator",
            member="{",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="the observed brace spelling of `(`",
            trigger=_cal("condition: {DAILY} | {MON}"),
        ),
        _row(
            surface="cal_operator",
            member="}",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="the observed brace spelling of `)`",
            trigger=_cal("condition: {DAILY} | {MON}"),
        ),
        _row(
            surface="cal_operator",
            member="&",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="intersects two operands",
            trigger=_cal("condition: MON & JAN"),
        ),
        _row(
            surface="cal_operator",
            member="|",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="unions two operands",
            trigger=_cal("condition: MON | TUE"),
        ),
        _row(
            surface="cal_operator",
            member="and",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="the word synonym of `&`",
            trigger=_cal("condition: MON AND JAN"),
        ),
        _row(
            surface="cal_operator",
            member="or",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="the word synonym of `|`",
            trigger=_cal("condition: MON OR TUE"),
        ),
        _row(
            surface="cal_operator",
            member="not",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="complements its operand",
            trigger=_cal("condition: NOT MON"),
        ),
        _row(
            surface="cal_operator",
            member="x",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="the X- prefix reads a token as its complement",
            trigger=_cal("condition: DAILY & XMON"),
        ),
        _row(
            surface="cal_operator",
            member=",",
            klass=SUPPORTED,
            cite="SEM-37, DL-60",
            effect="separates the rules of one calendar",
            trigger=_cal("condition: MON,TUE"),
        ),
    )
    + (
        _row(
            surface="cal_operator",
            member=",",
            facet="list-union",
            klass=PROVISIONAL,
            cite="SEM-37, DL-59",
            label="Q8d",
            sites=("autocal._exclusion_base#1",),
            protocol=_CAL_PROTOCOL,
            effect="the rules of one calendar union; an exclusion-only rule subtracts from"
            " that union",
            trigger=_cal("condition: MON,TUE"),
            quiet=_cal("condition: MON"),
        ),
        _row(
            surface="cal_operator",
            member="&",
            facet="flat-precedence",
            klass=PROVISIONAL,
            cite="SEM-37, DL-59",
            label="Q8d",
            sites=("autocal._parse_rule#1",),
            protocol=_CAL_PROTOCOL,
            effect="& and | evaluate flat left-to-right, with no precedence between them",
            trigger=_cal("condition: MON & JAN | TUE"),
            quiet=_cal("condition: MON"),
        ),
        _row(
            surface="cal_operator",
            member="|",
            facet="flat-precedence",
            klass=PROVISIONAL,
            cite="SEM-37, DL-59",
            label="Q8d",
            # the SAME pinned choice as `&#flat-precedence`, whose row owns
            # the `_parse_rule` marker; a sibling facet claims no site
            protocol=_CAL_PROTOCOL,
            effect="& and | evaluate flat left-to-right, with no precedence between them",
            trigger=_cal("condition: MON | JAN & TUE"),
            quiet=_cal("condition: MON"),
        ),
        _row(
            surface="cal_operator",
            member="and",
            facet="word-synonym",
            klass=SUPPORTED,
            cite="SEM-37, DL-58",
            effect="AND is an exact synonym of &; the word form was verified, unlike OR",
            trigger=_cal("condition: MON AND JAN"),
            quiet=_cal("condition: MON & JAN"),
        ),
        _row(
            surface="cal_operator",
            member="or",
            facet="word-synonym",
            klass=PROVISIONAL,
            cite="SEM-37, DL-59",
            label="Q8d",
            sites=("autocal.<module>#1",),
            protocol=_CAL_PROTOCOL,
            effect="OR is pinned as an exact synonym of |",
            trigger=_cal("condition: MON OR TUE"),
            quiet=_cal("condition: MON | TUE"),
        ),
    )
    + tuple(
        _row(
            surface="cal_action",
            member=f"{category}:{code}",
            klass=SUPPORTED,
            cite="SEM-38",
            effect=_ACTION_EFFECTS[(category, code)],
            trigger=_cal("condition: DAILY", f"{category}: {code.upper()}", holcal=True),
            quiet=_cal("condition: DAILY", holcal=True),
        )
        for category in ("non_workday", "holiday")
        for code in ("o", "s", "n", "w", "p")
    )
    + (
        _row(
            surface="cal_action",
            member="non_workday:n",
            facet="target-recheck",
            klass=PROVISIONAL,
            cite="SEM-38, DL-59",
            label="Q8c",
            sites=(
                "autocal.CompiledCalendar._replace#1",
                "autocal.CompiledCalendar._replace#2",
            ),
            protocol=_CAL_PROTOCOL,
            effect="a replacement target is final: the date-conditions are not"
            " re-checked and a replaced date never re-enters the other category."
            " The categories differ in what they avoid -- a holiday walk skips"
            " holidays, a non_workday walk does not, so non_workday W/P can land on"
            " one",
            trigger=_cal("condition: DAILY", "non_workday: N", "adjust: 1", holcal=True),
            quiet=_cal("condition: DAILY", "non_workday: N", holcal=True),
        ),
    )
)


# ------------------------------------------------------------------ scenarios

_SLA_JIL = _job(date_conditions="1", start_times='"08:00"', must_start_times='"+30"')
_MC_JIL = _job(date_conditions="1", start_times='"08:00"', must_complete_times='"+20"')

#: the QUE_WAIT status scenario's own estate: two job_load=1 starts against a
#: machine sized for one, so the second clears its condition gate and queues.
_QUE_WAIT_JIL = _estate(
    "insert_machine: M0\ntype: a\nnode_name: localhost\nmax_load: 1",
    "insert_job: J0\njob_type: c\ncommand: true\nmachine: M0\njob_load: 1\npriority: 1",
    "insert_job: J1\njob_type: c\ncommand: true\nmachine: M0\njob_load: 1\npriority: 1",
)

SCENARIO_ROWS: tuple[Row, ...] = (
    (
        _row(
            surface="event",
            member="STATUS",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="sets a job's status and wakes every job whose condition names it;"
            " INACTIVE on a box cascades to every job it contains (SEM-18)",
            trigger=_scn(BASE_JIL, "0 STATUS job=J0 status=SUCCESS"),
        ),
        _row(
            surface="event",
            member="STARTJOB",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="a schedule tick or operator start; it arms must_start whether or not it starts",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0"),
        ),
        _row(
            surface="event",
            member="FORCE_STARTJOB",
            klass=SUPPORTED,
            cite="ir-design ss7, DL-247",
            effect="starts a job past its condition gate and its machine's load limit;"
            " on a non-live ON_ICE or ON_HOLD job it clears that flag first, like an"
            " OFF_ICE/OFF_HOLD, then starts it (DL-243); named resources still gate it",
            trigger=_scn(BASE_JIL, "0 FORCE_STARTJOB job=J0"),
        ),
        _row(
            surface="event",
            member="SET_GLOBAL",
            revision=2,
            klass=SUPPORTED,
            cite="ir-design ss7, SEM-08",
            effect="stores a value, or with the value DELETE removes the global so that it reads"
            " as never set (SEM-08); either wakes every job whose condition reads the global",
            trigger=_scn(BASE_JIL, "0 SET_GLOBAL name=G0 value=1"),
        ),
        _row(
            surface="event",
            member="ON_ICE",
            revision=4,
            klass=SUPPORTED,
            cite="ir-design ss7, DL-254, DL-285, SEM-11",
            effect="ices a job: an ordinary downstream atom follows the vendor ON_ICE table"
            " (s/d/n true, f/t/exitcode false), a lookback-qualified atom reads satisfied"
            " regardless, and it never runs on a plain start (DL-243); ignored on a"
            " STARTING or RUNNING job (DL-254); on a member that has not run in its"
            " RUNNING box and holds no live or queued job, a completion moment for that box"
            " and its RUNNING ancestors (DL-285, DL-304); a box started with every direct member iced completes at its start"
            " under box-start-all-members-out=complete, the default (SEM-11)",
            trigger=_scn(BASE_JIL, "0 ON_ICE job=J0"),
        ),
        _row(
            surface="event",
            member="OFF_ICE",
            revision=2,
            klass=SUPPORTED,
            cite="ir-design ss7, SEM-20",
            effect="un-ices a job; conditions are deliberately NOT re-evaluated. Under"
            " off-ice-in-running-box=next-run, the default, a member of a RUNNING box that"
            " has not run there sits that run out",
            trigger=_scn(BASE_JIL, "0 OFF_ICE job=J0"),
        ),
        _row(
            surface="event",
            member="ON_HOLD",
            revision=2,
            klass=SUPPORTED,
            cite="ir-design ss7, DL-254",
            effect="holds a job: it stays startable but does not start; ignored on a"
            " STARTING or RUNNING job (DL-254)",
            trigger=_scn(BASE_JIL, "0 ON_HOLD job=J0"),
        ),
        _row(
            surface="event",
            member="OFF_HOLD",
            klass=SUPPORTED,
            cite="SEM-21, DL-599",
            effect="releases a hold, leaving an idle manual command or box ready for STARTJOB",
            trigger=_scn(BASE_JIL, "0 ON_HOLD job=J0", "1 OFF_HOLD job=J0"),
        ),
        _row(
            surface="event",
            member="ON_NOEXEC",
            revision=2,
            klass=SUPPORTED,
            cite="ir-design ss7, DL-254",
            effect="marks a job as not executing; it completes without running. It clears a"
            " hold and takes a queued job out of the queue, then retries the start; on a box"
            " it sets the box INACTIVE with every job it holds and flags every level. Ignored on an iced job, a"
            " RUNNING job, a STARTING non-box job and a box holding an iced, live or queued"
            " job (DL-254)",
            trigger=_scn(BASE_JIL, "0 ON_NOEXEC job=J0"),
        ),
        _row(
            surface="event",
            member="OFF_NOEXEC",
            revision=2,
            klass=SUPPORTED,
            cite="ir-design ss7, DL-254",
            effect="clears the noexec flag; on a box, on every job it holds at every level",
            trigger=_scn(BASE_JIL, "0 OFF_NOEXEC job=J0"),
        ),
        _row(
            surface="event",
            member="DISARM",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="drops a latched tick; no status moves, nothing wakes",
            trigger=_scn(BASE_JIL, "0 DISARM job=J0"),
        ),
        _row(
            surface="event",
            member="RELEASE_RESOURCE",
            klass=SUPPORTED,
            cite="ir-design ss7, DL-256",
            effect="frees every resource unit a job that is not running still holds and wakes"
            " the waiters; no status moves",
            trigger=_scn(BASE_JIL, "0 RELEASE_RESOURCE job=J0"),
        ),
        _row(
            surface="event",
            member="KILLJOB",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="terminates a running job, or dequeues and terminates a queued one; on a job"
            " that is neither, one EVENT_IGNORED trace line and nothing else moves",
            trigger=_scn(BASE_JIL, "0 KILLJOB job=J0"),
        ),
        _row(
            surface="event",
            member="SEND_SIGNAL",
            klass=REFUSED,
            cite="runner_stops.EngineStops.signal_refusal, DL-586",
            effect="a rehearsal has no process to signal: the engine refuses the event with"
            " job_not_running and the rehearsal fails; on a running engine the oracle takes it"
            " as a no-op and the engine writes the signals to the attempt's wrapper",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 SEND_SIGNAL job=J0 signals=[10]"),
        ),
        _row(
            surface="event",
            member="CLEAR_SCHEDULE_FAULT",
            klass=REFUSED,
            cite="oracle.Oracle._dispatch, DL-592",
            effect="rehearsal cannot supply the required job revision; the control protocol"
            " takes the current revision and tests the repaired schedule before clearing",
            trigger=_scn(BASE_JIL, "0 CLEAR_SCHEDULE_FAULT job=J0 bare_refusal=uninjectable"),
        ),
        _row(
            surface="event",
            member="TIMER",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="a due deadline or deferred start firing off the timer heap",
            trigger=_scn(BASE_JIL, "0 TIMER job=J0"),
        ),
    )
    + (
        _row(
            surface="event",
            member="MUST_START_ALARM",
            klass=SUPPORTED,
            cite="SEM-34",
            effect="emitted when a must_start deadline passes with no new run; no status moves",
            trigger=_scn(
                _estate(_SLA_JIL, TICKER_BLOCK),
                "0 ON_HOLD job=J0",
                "0 STARTJOB job=J0",
                "31 STATUS job=TICK status=SUCCESS",
            ),
        ),
        _row(
            surface="event",
            member="MUST_COMPLETE_ALARM",
            klass=SUPPORTED,
            cite="SEM-34",
            effect="emitted when a must_complete deadline passes before the run its tick asked"
            " for completed, including a run that never began (DL-248)",
            trigger=_scn(
                _estate(_MC_JIL, TICKER_BLOCK),
                "0 STARTJOB job=J0",
                "21 STATUS job=TICK status=SUCCESS",
            ),
        ),
        _row(
            surface="event",
            member="ON_ICE",
            facet="armed",
            klass=PROVISIONAL,
            cite="SEM-20, oracle.Oracle._w_ice_on",
            label="Q3d",
            sites=("oracle_writers.OracleWriters._w_ice_on#1",),
            protocol="Q3d",
            effect="a pre-existing arm survives the ice round trip untouched",
            trigger=_scn(BASE_JIL, "0 ON_ICE job=J0", "1 OFF_ICE job=J0"),
            quiet=_scn(BASE_JIL, "0 ON_HOLD job=J0", "1 OFF_HOLD job=J0"),
        ),
        _row(
            surface="event",
            member="ON_ICE",
            facet="lookback atom",
            klass=PROVISIONAL,
            cite="SEM-20, DL-243, semantics.iced_atom_truth",
            label="Q10",
            sites=("semantics.iced_atom_truth#1",),
            effect="a LOOKBACK-qualified atom on an iced job reads true, lookback"
            " ignored, as the AutoSys 24.2 condition attribute page states; an ORDINARY"
            " atom (no lookback) follows the Start Conditions on-ice table, which does"
            " not separate lookback atoms, so which page a live instance follows stays"
            " open. The ice-lookback=ordinary switch selects the table's reading (DL-252)",
            trigger=_scn(BASE_JIL, "0 ON_ICE job=J0"),
            quiet=_scn(BASE_JIL, "0 ON_HOLD job=J0"),
        ),
        _row(
            surface="event",
            member="ON_ICE",
            facet="running",
            revision=2,
            klass=SUPPORTED,
            cite="SEM-20, DL-254, oracle.Oracle._oob_ignored",
            effect="ON_ICE sent to a STARTING or RUNNING job is ignored: no flag, no wake,"
            " one EVENT_IGNORED trace line; the run completes and reads normally",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 ON_ICE job=J0"),
            quiet=_scn(BASE_JIL, "0 ON_ICE job=J0"),
        ),
        _row(
            surface="event",
            member="ON_ICE",
            facet="queued",
            klass=PROVISIONAL,
            cite="DL-50, oracle.Oracle._w_iced_waiter",
            label="Qr5",
            effect="icing a queued job dequeues it and settles it INACTIVE now, rather than"
            " leaving it in QUE_WAIT",
            trigger=_scn(
                _QUE_WAIT_JIL,
                "0 STARTJOB job=J0",
                "0 STARTJOB job=J1",
                "1 ON_ICE job=J1",
            ),
            quiet=_scn(BASE_JIL, "0 ON_ICE job=J0"),
        ),
        _row(
            surface="event",
            member="KILLJOB",
            facet="queued",
            klass=PROVISIONAL,
            cite="DL-50, oracle.Oracle._w_kill_waiter",
            label="Qr5",
            effect="killing a queued job dequeues it, consumes its arm and TERMINATEs it",
            trigger=_scn(
                _QUE_WAIT_JIL,
                "0 STARTJOB job=J0",
                "0 STARTJOB job=J1",
                "1 KILLJOB job=J1",
            ),
            quiet=_scn(BASE_JIL, "0 KILLJOB job=J0"),
        ),
    )
    + (
        _row(
            surface="status",
            member="INACTIVE",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="the resting status; a live job driven back to it releases everything it held",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 STATUS job=J0 status=INACTIVE"),
        ),
        _row(
            surface="status",
            member="STARTING",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="the gate has cleared and the adapter has been handed the run",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0"),
        ),
        _row(
            surface="status",
            member="RUNNING",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="the command is live and holds whatever capacity it acquired",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0"),
        ),
        _row(
            surface="status",
            member="SUCCESS",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="a terminal verdict; SEM-09 decides it from the exit code",
            trigger=_scn(BASE_JIL, "0 STATUS job=J0 status=SUCCESS"),
        ),
        _row(
            surface="status",
            member="FAILURE",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="a terminal verdict; SEM-09 decides it from the exit code",
            trigger=_scn(BASE_JIL, "0 STATUS job=J0 status=FAILURE"),
        ),
        _row(
            surface="status",
            member="TERMINATED",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="a kill that actually happened, never inferred from a missing record",
            trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 KILLJOB job=J0"),
        ),
        _row(
            surface="status",
            member="QUE_WAIT",
            klass=SUPPORTED,
            cite="ir-design ss7",
            effect="the start cleared its condition gate but not its capacity gate",
            trigger=_scn(_QUE_WAIT_JIL, "0 STARTJOB job=J0", "0 STARTJOB job=J1"),
        ),
    )
    + (
        _row(
            surface="timer",
            member="must_start",
            klass=SUPPORTED,
            cite="PR-09, oracle.Oracle._schedule_timer",
            effect="armed by the schedule tick; it raises MUST_START_ALARM if no new run began",
            trigger=_scn(_SLA_JIL, "0 STARTJOB job=J0"),
        ),
        _row(
            surface="timer",
            member="must_complete",
            klass=SUPPORTED,
            cite="PR-09, oracle.Oracle._schedule_timer",
            effect="armed by the schedule tick; it raises MUST_COMPLETE_ALARM if the run the"
            " tick asked for has not completed (DL-248)",
            trigger=_scn(_MC_JIL, "0 STARTJOB job=J0"),
        ),
        _row(
            surface="timer",
            member="term_run_time",
            klass=SUPPORTED,
            cite="PR-09, oracle.Oracle._schedule_timer",
            effect="armed by the start; it TERMINATEs a run still live at the deadline"
            "; zero means no limit and arms no timer (DL-241)",
            trigger=_scn(_job(term_run_time="15"), "0 STARTJOB job=J0"),
        ),
        _row(
            surface="timer",
            member="deferred_cause",
            klass=SUPPORTED,
            cite="PR-09, oracle.Oracle._schedule_timer",
            effect="the fourth timer shape: a run_window-deferred start replaying its"
            " own provenance; with `rescan_run` it resumes queued-recheck's scan for an"
            " eligible day instead of attempting a start (DL-257)",
            trigger=_scn(
                _job(date_conditions="1", days_of_week="all", run_window='"09:00-10:00"'),
                "0 STARTJOB job=J0",
            ),
        ),
    )
)


# ------------------------------------------------------------------ profile


def _profile_row(member: str, value: str, cite: str, effect: str) -> Row:
    """One profile_field row. `value` is the JSON value literal for
    `member`, so the fixture does not repeat the field name."""
    return _row(
        surface="profile_field",
        member=member,
        klass=SUPPORTED,
        cite=cite,
        effect=effect,
        trigger='{"%s": %s}' % (member, value),
    )


_PROFILE_FACETS: tuple[Row, ...] = (
    _row(
        surface="profile_field",
        member="fw_default_interval_us",
        facet="rounding",
        klass=PROVISIONAL,
        cite="runner_startup.wire_from_profile, DL-122",
        effect="no shipped surface sets a value that is not whole seconds. A hand-pinned one"
        " is wired rounded half to even (at least 1 s), not at the pinned interval, and"
        " resume refuses it as profile drift. No label was opened for the conversion",
        trigger='{"fw_default_interval_us": 500000}',
        quiet='{"fw_default_interval_us": 30000000}',
    ),
)

PROFILE_ROWS: tuple[Row, ...] = (
    (
        *(
            _row(
                surface="profile_field",
                member=name,
                klass=SUPPORTED,
                cite="runtime_policy.RuntimePolicySettings, DL-492",
                effect=effect,
                trigger='{"%s": %s}' % (name, value),
            )
            for name, value, effect in (
                (
                    "job_profile",
                    '"/tmp/synthetic-profile"',
                    "site profile is sourced before the job profile",
                ),
                ("job_shell", '"/bin/sh"', "selected shell runs the attempt script with -c"),
                (
                    "std_file_mode",
                    '"truncate"',
                    "unprefixed explicit outputs use the selected append or truncate mode; default logs append",
                ),
                (
                    "set_job_attribute_environmentals",
                    "false",
                    "controls generated job attribute environment variables",
                ),
            )
        ),
        _profile_row(
            "kill_signals",
            "[15, 9]",
            "DL-462, DL-576, runner_stops.EngineStops.stop",
            "ordered KILLJOB signals, five seconds apart, sent by the wrapper; later kills take"
            " policy updates",
        ),
        _profile_row(
            "job_exec",
            "true",
            "runtime_policy.not_exec, DL-586",
            "a command that is one program by its absolute path with plain arguments runs as"
            " exec COMMAND, so SEND_SIGNAL reaches the program; later launches take updates",
        ),
        _profile_row(
            "job_env",
            '{"AUTOSERV": "synthetic"}',
            "DL-447, runner_environment.validate_job_env",
            "literal job environment overrides applied through configuration revisions;"
            " instance variables come exclusively from this map",
        ),
        _profile_row(
            "default_tz",
            '"Europe/Berlin"',
            "DL-122, SEM-35",
            "the zone a job with no timezone of its own is read in",
        ),
        _profile_row(
            "tz_aliases",
            '{"EST5EDT": "America/New_York"}',
            "DL-122, DL-62",
            "the site-local zone-name table; a name only it resolves fails without it",
        ),
        _profile_row(
            "as_machine",
            '["greezy_spoon"]',
            "DL-122, DL-52",
            "the machine names this runner answers to, sorted and de-duplicated",
        ),
        _profile_row(
            "machine_policy",
            '"local-eligible"',
            "DL-122, DL-49",
            "how the one ambiguous machine verdict resolves",
        ),
        _profile_row(
            "fw_default_interval_us",
            "30000000",
            "runner-design ss6, DL-122",
            "the poll interval an FW job with no watch_interval uses",
        ),
        _profile_row(
            "semantics",
            '{"ice-lookback": "ordinary"}',
            "DL-122, runner-design ss8a, DL-252",
            "explicit semantic-switch overrides only, an explicit default normalized away;"
            " written {} when there is none",
        ),
    )
    + (
        *(
            _row(
                surface="profile_alt",
                member=f"std_file_mode={mode}",
                klass=SUPPORTED,
                cite="runtime_policy.RuntimePolicySettings, DL-492",
                effect="default mode for unprefixed explicit outputs; default logs always append",
                trigger='{"std_file_mode": "%s"}' % mode,
            )
            for mode in ("append", "truncate")
        ),
        _row(
            surface="profile_alt",
            member="machine_policy=strict",
            klass=SUPPORTED,
            cite="runner-design ss8, DL-49",
            effect="a job whose machine does not resolve local is refused",
            trigger='{"machine_policy": "strict"}',
        ),
        _row(
            surface="profile_alt",
            member="machine_policy=local-eligible",
            klass=SUPPORTED,
            cite="runner-design ss8, DL-49",
            effect="only a MIXED pool runs here, with a warning that pool placement was"
            " ignored; a foreign or unreadable machine still refuses",
            trigger='{"machine_policy": "local-eligible"}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.ice-lookback=true",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-05, DL-252",
            effect="the default: a lookback-qualified atom on an iced predecessor"
            " reads true, every atom kind, lookback ignored",
            trigger='{"semantics": {"ice-lookback": "true"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.ice-lookback=ordinary",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-20, DL-243, DL-252",
            effect="the qualifier is dropped on an iced predecessor and the ordinary"
            " on-ice table applies: s, d, n true; f, t, exitcode false",
            trigger='{"semantics": {"ice-lookback": "ordinary"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.renewable-free=Y",
            klass=SUPPORTED,
            cite="runner-design ss8a, DL-256",
            effect="the default and the vendor's: a renewable request with no FREE frees on"
            " SUCCESS only and holds its units after FAILURE or TERMINATED",
            trigger='{"semantics": {"renewable-free": "Y"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.renewable-free=A",
            klass=SUPPORTED,
            cite="runner-design ss8a, DL-50, DL-256",
            effect="a renewable request with no FREE frees its units on every completion,"
            " dsl41's reading before DL-256",
            trigger='{"semantics": {"renewable-free": "A"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.queued-recheck=0",
            klass=SUPPORTED,
            cite="runner-design ss8a, DL-50, DL-257",
            effect="the default: a job leaving QUE_WAIT starts without re-checking its"
            " condition, run_window or calendars",
            trigger='{"semantics": {"queued-recheck": "0"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.queued-recheck=1",
            klass=SUPPORTED,
            cite="runner-design ss8a, DL-257",
            effect="a job leaving QUE_WAIT re-checks its condition, run_window and"
            " exclude_calendar; on a failure it goes INACTIVE without starting, its arm"
            " cleared. A member of a running box that fails its condition waits"
            " unresolved: with no date conditions it starts on its condition's next"
            " edge, with them on its next tick in that box run. A run_window failure"
            " takes DL-246's skip or deferral; a day failure of a job with no ticks is"
            " deferred to its next eligible window opening",
            trigger='{"semantics": {"queued-recheck": "1"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.queued-recheck=2",
            klass=SUPPORTED,
            cite="runner-design ss8a, DL-257",
            effect="as 1, and a job leaving QUE_WAIT on a day that is not a run day by its"
            " run_calendar or days_of_week does not start",
            trigger='{"semantics": {"queued-recheck": "2"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.fw-existence=stable",
            klass=SUPPORTED,
            cite="runner-design ss6, ss8a, ss15 E6, DL-258",
            effect="the default: two stable qualifying polls under runner-design ss6;"
            " exact paths without sampled history compare size, wildcards and sampled runs compare"
            " five metadata fields per pathname (DL-461, DL-467), like a job with a positive"
            " minimum size",
            trigger='{"semantics": {"fw-existence": "stable"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.fw-existence=immediate",
            klass=SUPPORTED,
            cite="runner-design ss6, ss8a, ss15 E6, DL-250, DL-258",
            effect="the vendor reading: with no positive watch_file_min_size, a qualifying"
            " original first poll completes immediately; later arrivals require two stable"
            " polls under runner-design ss6",
            trigger='{"semantics": {"fw-existence": "immediate"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.wekr-first-week=first-full",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-37, DL-259",
            effect="the default: a WEKR token's week 1 starts on the first anchor day on or"
            " after January 1, and the days before it are in no numbered week",
            trigger='{"semantics": {"wekr-first-week": "first-full"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.wekr-first-week=partial",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-37, DL-259",
            effect="a WEKR token's week 1 runs from January 1 to the day before the first"
            " anchor day; unless January 1 is the anchor day, every week number is one higher",
            trigger='{"semantics": {"wekr-first-week": "partial"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.dst-start-times=vendor",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-32, DL-260",
            effect="the default: on a one-hour DST change at 02:00 local, start_times in the"
            " repeated hour fire in the second pass, start_mins in both passes, and the"
            " first start time in the missing hour fires at 03:00 plus its minute as"
            " seconds; later ones and missing-hour start_mins ticks do not fire",
            trigger='{"semantics": {"dst-start-times": "vendor"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.dst-start-times=fold0",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-32, DL-260",
            effect="start_times and start_mins convert at PEP 495 fold=0: a repeated wall"
            " time fires once, in the first pass, and every missing one fires past the gap",
            trigger='{"semantics": {"dst-start-times": "fold0"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.off-ice-in-running-box=next-run",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-20, SEM-11",
            effect="the default and the vendor's: a member taken off ice while its box runs,"
            " before it ran there, sits that run out; a plain start of it is refused, the"
            " box completes without it while it reads INACTIVE, and FORCE_STARTJOB still"
            " starts it",
            trigger='{"semantics": {"off-ice-in-running-box": "next-run"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.off-ice-in-running-box=same-run",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-20",
            effect="a member taken off ice while its box runs re-enters that run: it may"
            " start on its condition's next edge, and the box waits for it",
            trigger='{"semantics": {"off-ice-in-running-box": "same-run"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.box-start-all-members-out=complete",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-11",
            effect="the default: a box whose start leaves no member in the run, every direct"
            " member on ice or no members, completes at its start through the completion door",
            trigger='{"semantics": {"box-start-all-members-out": "complete"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.box-start-all-members-out=wait",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-11",
            effect="a box whose start leaves no member in the run stays RUNNING until an"
            " operator acts",
            trigger='{"semantics": {"box-start-all-members-out": "wait"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.idle-box-iced-member=ignore",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-15",
            effect="the default: a box that is not running re-derives its status without an"
            " iced member that is out of the run, so a completed box does not flip when a job"
            " inside an iced subbox, or an iced member given a status, ends later",
            trigger='{"semantics": {"idle-box-iced-member": "ignore"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.idle-box-iced-member=vote",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-15",
            effect="a box that is not running re-derives its status from an iced member's own"
            " status too, so a completed box can flip through it",
            trigger='{"semantics": {"idle-box-iced-member": "vote"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.box-terminator-on-terminated=true",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-14",
            effect="the default and the vendor's: a box_terminator member that ends FAILURE"
            " or TERMINATED terminates its running box",
            trigger='{"semantics": {"box-terminator-on-terminated": "true"}}',
        ),
        _row(
            surface="profile_alt",
            member="semantics.box-terminator-on-terminated=false",
            klass=SUPPORTED,
            cite="runner-design ss8a, SEM-14",
            effect="only a box_terminator member that ends FAILURE terminates its running"
            " box; one that ends TERMINATED leaves it running",
            trigger='{"semantics": {"box-terminator-on-terminated": "false"}}',
        ),
    )
    + _PROFILE_FACETS
)


# ------------------------------------------------------------------ adapters

#: An `outcome` fixture NAMES a result shape; nothing executes it. The
#: detector is string equality, and the proof that these shapes are the ones
#: the code can build is the AST derivation, not the fixture (S2's collector
#: is what will observe one).
#: Every `Failed(` / `Terminated(` template the adapter layer can build, as
#: the test derives them: a constant is itself, an f-string is its constant
#: parts with `{}` where a value goes, and anything else is `<dynamic:...>`
#: qualified by the function that builds it (DL-209, R-a).


ADAPTER_ROWS: tuple[Row, ...] = (
    _row(
        surface="adapter_outcome",
        member="int",
        klass=SUPPORTED,
        cite="runner-design ss6, SEM-09",
        effect="a raw exit code; the SUCCESS/FAILURE verdict over it stays oracle-side",
        trigger="int",
        quiet="Terminated",
    ),
    _row(
        surface="adapter_outcome",
        member="Terminated",
        klass=SUPPORTED,
        cite="runner-design ss6, DL-41a",
        effect="an OBSERVED kill; the engine injects STATUS TERMINATED for it",
        trigger="Terminated",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed",
        klass=SUPPORTED,
        cite="runner-design ss6",
        effect="a completion with no raw exit code; the engine injects STATUS FAILURE"
        " with the cause",
        trigger="Failed",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed=malformed status record: outcome 'exited' with exit_code={}",
        klass=REFUSED,
        cite="runner_adapters.decode_spool_record, runner_adapters.outcome_from_status",
        effect="an 'exited' record with no exit code from 0 to 255 is refused by the spool"
        " reader and gives no outcome (DL-582); the mapping's truthful FAILURE stays the last"
        " guard, never something a downstream success could consume",
        trigger="Failed=malformed status record: outcome 'exited' with exit_code={}",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed=unrecognized status record outcome {}",
        klass=REFUSED,
        cite="runner_adapters.decode_spool_record, runner_adapters.outcome_from_status",
        effect="a status record whose outcome the protocol does not define is refused by the"
        " spool reader and gives no outcome, never guessed (DL-582); the mapping's FAILURE"
        " stays the last guard",
        trigger="Failed=unrecognized status record outcome {}",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed=spawn failed: {}",
        klass=SUPPORTED,
        cite="runner_adapters.outcome_from_status",
        effect="the wrapper recorded that the spawn itself failed; the run never started",
        trigger="Failed=spawn failed: {}",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed=wrapper_spawn_failed",
        klass=SUPPORTED,
        cite="runner_attempts.oracle_input_for, DL-424",
        effect="an attempt whose spawn failed, launched or not, feeds FAILURE; the attempt's"
        " outcome keeps the error and the wrapper's record as evidence",
        trigger="Failed=wrapper_spawn_failed",
    ),
    _row(
        surface="adapter_outcome",
        member="Failed=interrupted",
        klass=PROVISIONAL,
        cite="runner_attempts.follow_up_plan, DL-424",
        label="E7",
        sites=("runner_attempts.follow_up_plan#1",),
        effect="an interrupted attempt of a job named in non-idempotent.toml, an unobservable"
        " one included, feeds FAILURE before the job is put ON_HOLD with the evidence; an"
        " idempotent job's unobservable attempt is run again, so E7's FAILURE default no"
        " longer applies to an attempt the interruption rule reaches (DL-424)",
        trigger="Failed=interrupted",
    ),
    _row(
        surface="adapter_outcome",
        member="Terminated=<dynamic:outcome_from_status>",
        klass=SUPPORTED,
        cite="runner_adapters.outcome_from_status, DL-41a",
        effect="a signaled status record carries its signal into the TERMINATED verdict; a"
        " terminated record names a stop, which the interruption rule takes, or the"
        " spawn-record failure, which ends as spawn_failed (DL-582)",
        trigger="Terminated=<dynamic:outcome_from_status>",
    ),
    _row(
        surface="adapter_outcome",
        member="Terminated",
        facet="external-signal",
        klass=PROVISIONAL,
        cite="runner_adapters",
        label="E8",
        sites=("runner_adapters.outcome_from_status#1",),
        protocol="E8",
        effect="a kill by an external signal is reported as TERMINATED, the same verdict"
        " an oracle-ordered kill gets",
        trigger="Terminated",
        quiet="int",
    ),
    _row(
        surface="adapter_policy",
        member="unscripted-completion",
        klass=SUPPORTED,
        cite="runner_adapters.FakeAdapter",
        effect="a rehearsed run with no script entry completes instantly with exit code 0",
        trigger="int",
        quiet="Failed",
    ),
    _row(
        surface="adapter_policy",
        member="no-retry",
        klass=PASSTHROUGH,
        cite="DL-485",
        effect="adapters and simulation never retry; the live engine retries CMD failing exits",
        trigger="Failed",
        quiet="int",
    ),
    _row(
        surface="adapter_policy",
        member="no-timeout",
        klass=SUPPORTED,
        cite="runner_adapters.LocalCommandAdapter",
        effect="the adapter imposes no timeout of its own; term_run_time is the oracle's timer",
        trigger="Terminated",
        quiet="int",
    ),
)


# ------------------------------------------------- engine-side value surfaces

#: A `site` fixture is a `module.qualname` string; the detector parses that
#: function and answers whether it stamps the member. Circularity is bounded
#: on purpose: the fixture names WHERE the provenance is stamped, and the
#: domain is derived from every `source=` constant in the package, so a new
#: provenance with no row still fails.
EVENT_SOURCE_ROWS: tuple[Row, ...] = (
    _row(
        surface="event_source",
        member="scheduler",
        klass=SUPPORTED,
        cite="ir-design ss7, DL-68, runner.Engine.run_until_quiescent",
        effect="the start came from a calendar tick, so a journal reader can tell it from"
        " an operator's sendevent",
        trigger="runner.Engine._loop",
        quiet="runner.Engine.submit",
    ),
    _row(
        surface="event_source",
        member="control",
        klass=SUPPORTED,
        cite="ir-design ss7, DL-68, runner.Engine.inject",
        effect="the event crossed the ss10 control socket, or a rehearsal script stood in"
        " for one; it is not something the engine raised itself",
        trigger="runner.Engine.inject",
        quiet="runner.Engine._enqueue",
    ),
    _row(
        surface="event_source",
        member="reconcile",
        klass=SUPPORTED,
        cite="ir-design ss7, DL-68, runner.Engine.perform_plan",
        effect="the completion came from resolving an incomplete run at restart, not from a"
        " live adapter; it still goes through the ss4 stale gate",
        trigger="runner.Engine.perform_plan",
        quiet="runner.Engine.inject",
    ),
    _row(
        surface="event_source",
        member="adapter",
        klass=SUPPORTED,
        cite="ir-design ss7, DL-68, runner.Engine._enqueue",
        effect="the event is a live adapter completion -- the stamp that subjects it to the"
        " ss4 stale gate; it is the DEFAULT provenance of an engine-raised input",
        trigger="runner.Engine._enqueue",
        quiet="runner.Engine.inject",
    ),
)


BOX_ARM_JIL = _estate(
    MACHINE_BLOCK,
    "insert_job: BOX0\njob_type: b",
    "insert_job: MEM\njob_type: c\ncommand: true\nmachine: M0\nbox_name: BOX0\n"
    'condition: s(GATE)\ndate_conditions: 1\ndays_of_week: all\nstart_times: "08:00"',
    "insert_job: GATE\njob_type: c\ncommand: true\nmachine: M0",
)
EDIT_WINDOW_JIL = _estate(
    MACHINE_BLOCK,
    "insert_job: BOX0\njob_type: b",
    "insert_job: MEM\njob_type: c\ncommand: true\nmachine: M0\nbox_name: BOX0\n"
    'date_conditions: 1\nrun_window: "10:00-11:00"',
)
SLA_START_JIL = _estate(
    _job(date_conditions="1", days_of_week="all", start_times='"08:00"', must_start_times='"+30"'),
    TICKER_BLOCK,
)
SLA_COMPLETE_JIL = _estate(
    _job(
        date_conditions="1", days_of_week="all", start_times='"08:00"', must_complete_times='"+20"'
    ),
    TICKER_BLOCK,
)

#: Every out-of-band marker `Oracle._record` can write: a trace line that is
#: not a status transition. The status surface derives `JobStatus`; this one
#: derives the vocabulary beside it.
TRACE_MARKER_ROWS: tuple[Row, ...] = (
    _row(
        surface="trace_marker",
        member="ON_ICE",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the job is iced: an ordinary downstream atom follows the vendor ON_ICE table"
        " (s/d/n true, f/t/exitcode false), a lookback-qualified atom reads satisfied"
        " regardless, and it never runs on a plain start (DL-243)",
        trigger=_scn(BASE_JIL, "0 ON_ICE job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="OFF_ICE",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the ice is cleared; conditions are deliberately NOT re-evaluated",
        trigger=_scn(BASE_JIL, "0 ON_ICE job=J0", "1 OFF_ICE job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="ON_HOLD",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the job is held: it stays startable but no start goes through",
        trigger=_scn(BASE_JIL, "0 ON_HOLD job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="OFF_HOLD",
        klass=SUPPORTED,
        cite="SEM-21, DL-599",
        effect="the hold is released, leaving an idle manual command or box ready for STARTJOB",
        trigger=_scn(BASE_JIL, "0 ON_HOLD job=J0", "1 OFF_HOLD job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="ON_NOEXEC",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the job is marked not-executing; it completes without running",
        trigger=_scn(BASE_JIL, "0 ON_NOEXEC job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="OFF_NOEXEC",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the noexec flag is cleared",
        trigger=_scn(BASE_JIL, "0 ON_NOEXEC job=J0", "1 OFF_NOEXEC job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="DISARM",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="an explicit journaled disarm: the latched tick is dropped and nothing else moves",
        trigger=_scn(BASE_JIL, "0 DISARM job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="RELEASE_RESOURCE",
        klass=SUPPORTED,
        cite="ir-design ss7, DL-256, oracle.Oracle._record",
        effect="the operator returns the units the job still held to the pool; a recorded"
        " no-op when the job holds nothing or is running",
        trigger=_scn(BASE_JIL, "0 RELEASE_RESOURCE job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="START_REFUSED",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="a start request the oracle declined, with the reason it declined it",
        trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 STARTJOB job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="EVENT_IGNORED",
        klass=SUPPORTED,
        cite=(
            "ir-design ss7, DL-254, oracle.Oracle._oob_ignored, oracle.Oracle._w_flag_ignored,"
            " oracle.Oracle._w_kill_ignored"
        ),
        effect="an ON_ICE, ON_HOLD or ON_NOEXEC the vendor ignores for the job's status, or a"
        " KILLJOB on a job that is not running or queued; nothing else moves",
        trigger=_scn(BASE_JIL, "0 STARTJOB job=J0", "1 ON_HOLD job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="SCHED_ARM",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="a schedule tick that could not start the job latched instead",
        trigger=_scn(SLA_START_JIL, "0 ON_HOLD job=J0", "0 STARTJOB job=J0"),
    ),
    _row(
        surface="trace_marker",
        member="SCHED_DISARM",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="an unconsumed member arm died with the box run that armed it",
        trigger=_scn(
            BOX_ARM_JIL,
            "0 STARTJOB job=BOX0",
            "1 STARTJOB job=MEM",
            "2 STATUS job=BOX0 status=SUCCESS",
        ),
    ),
    _row(
        surface="trace_marker",
        member="SCHED_NO_START",
        klass=SUPPORTED,
        cite="DL-591, oracle.Oracle._warn_stranded_edits",
        effect="a dated member lost its start path and its running box still waits for it",
        trigger=_scn(EDIT_WINDOW_JIL, "0 STARTJOB job=BOX0", "5 EDIT_WINDOW window=06:00-07:59"),
        quiet=_scn(EDIT_WINDOW_JIL, "0 STARTJOB job=BOX0", "5 EDIT_WINDOW window=11:00-12:00"),
    ),
    _row(
        surface="trace_marker",
        member="MUST_START_ALARM",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the must_start deadline passed with no new run; no status moved",
        trigger=_scn(
            SLA_START_JIL,
            "0 ON_HOLD job=J0",
            "0 STARTJOB job=J0",
            "31 STATUS job=TICK status=SUCCESS",
        ),
    ),
    _row(
        surface="trace_marker",
        member="MUST_COMPLETE_ALARM",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="the must_complete deadline passed before the run its tick asked for"
        " completed; no status moved",
        trigger=_scn(SLA_COMPLETE_JIL, "0 STARTJOB job=J0", "21 STATUS job=TICK status=SUCCESS"),
    ),
    _row(
        surface="trace_marker",
        member="RUN_WINDOW_DEFER",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="a start outside the run_window, closer to the next opening, was queued for it",
        trigger=_scn(
            _job(date_conditions="1", days_of_week="all", run_window='"09:00-10:00"'),
            "0 STARTJOB job=J0",
        ),
    ),
    _row(
        surface="trace_marker",
        member="RUN_WINDOW_SKIP",
        klass=SUPPORTED,
        cite="ir-design ss7, oracle.Oracle._record",
        effect="a start outside the run_window, closer to the previous close, was dropped;"
        " the job reads INACTIVE (DL-246)",
        trigger=_scn(
            _job(date_conditions="1", days_of_week="all", run_window='"06:00-07:00"'),
            "0 STARTJOB job=J0",
        ),
    ),
)


FOREIGN_MACHINE = "insert_machine: FAR\ntype: a\nnode_name: otherhost"
LOCAL_MACHINE = "insert_machine: LOC\ntype: a\nnode_name: localhost"
POOL_MACHINE = "insert_machine: POOL\ntype: v\nmachine: LOC\nmachine: FAR"


def _placed(machine: str, *blocks: str) -> str:
    """An estate whose one job is placed on `machine`."""
    return _estate(
        MACHINE_BLOCK,
        *blocks,
        f"insert_job: J0\njob_type: c\ncommand: true\nmachine: {machine}",
    )


LOCAL_ESTATE = _placed("LOC", LOCAL_MACHINE)
FOREIGN_ESTATE = _placed("FAR", FOREIGN_MACHINE)

#: Preflight's own verdict vocabulary. Fixtures here deliberately produce
#: preflight findings -- that is what the surface enumerates.
#: The codes below, plus the two no JIL can reach. An unreachable row says so
#: on the row (`reachable=False`); both its fixtures are ordinary estates that
#: show the gate passing, so it names its quiet explicitly -- the base estate
#: is already its trigger, and a row's two fixtures must differ
#: (DL-75 review 2026-09-19).
PREFLIGHT_CODE_ROWS: tuple[Row, ...] = (
    *(
        _row(
            surface="preflight_code",
            member=code,
            klass=REFUSED,
            cite="runner_preflight.execution_policy_preflight, runtime_policy.job_policy",
            effect=effect,
            trigger=trigger,
        )
        for code, effect, trigger in (
            ("auto-delete", "automatic deletion is refused", _job(auto_delete="1")),
            (
                "external-instance",
                "cross-instance conditions are refused for real execution",
                _job("insert_xinst: PRD\nxtype: a", condition="s(REMOTE^PRD)"),
            ),
            (
                "fw-execution",
                "file-watcher profiles and streams are refused",
                _job(**{**_FW_JOB, "std_out_file": "/tmp/synthetic"}),
            ),
            (
                "heartbeat-unsupported",
                "positive heartbeat intervals are refused",
                _job(heartbeat_interval="1"),
            ),
            ("job-class", "unqualified job classes are refused", _job(job_class="synthetic")),
            (
                "notification-hook",
                "enabled notifications require a configured hook",
                _job(send_notification="1"),
            ),
            (
                "notification-unsupported",
                "unqualified notification templates and filters are refused",
                _job(notification_template="synthetic"),
            ),
            ("permission", "per-job permissions are refused", _job(permission="gx")),
            (
                "runtime-attribute",
                "out-of-range or malformed runtime attributes are refused",
                _job(max_run_alarm="-1"),
            ),
            (
                "std-file",
                "invalid stream prefixes and targets are refused",
                _job(std_out_file="> output"),
            ),
            (
                "watch-pattern",
                "unsupported watcher patterns are refused",
                _job(**{**_FW_JOB, "watch_file": "/tmp/[ab]"}),
            ),
        )
    ),
    *(
        _row(
            surface="preflight_code",
            member=code,
            klass=REFUSED,
            cite="runner_preflight.execution_policy_preflight",
            effect=effect,
            trigger=trigger,
        )
        for code, effect, trigger in (
            (
                "profile",
                "an unreadable profile is refused",
                _job(profile="/missing/synthetic-profile"),
            ),
            ("shell", "unsupported JIL shell is refused", _job(shell="/bin/sh")),
            ("ulimit", "invalid resource limits are refused", _job(ulimit="invalid")),
        )
    ),
    _row(
        surface="preflight_code",
        member="runtime-variable",
        klass=REFUSED,
        cite="runner_preflight.runtime_variable_preflight, DL-447",
        effect="unavailable variables or unsupported dollar syntax in stream paths refuse"
        " real execution; variable-bearing watch_file is refused",
        trigger=_job(std_out_file="${}"),
    ),
    _row(
        surface="preflight_code",
        member="resources",
        klass=REFUSED,
        cite="runner_preflight._resource_preflight, DL-50",
        effect="a resource the oracle cannot model faithfully refuses the run",
        trigger=_job("insert_resource: R0\nres_type: R", resources="(R0, QUANTITY=1)"),
    ),
    _row(
        surface="preflight_code",
        member="owner",
        klass=REFUSED,
        cite="runner_preflight._owner_preflight",
        effect="an owner other than the invoking user refuses the run: there is no setuid",
        trigger=_job(owner="someone_else"),
    ),
    _row(
        surface="preflight_code",
        member="envvars",
        klass=REFUSED,
        cite="runner_preflight._execution_input_preflight, DL-240",
        effect="envvars on a CMD job's ExecSpec is carried but the adapter never"
        " applies it to the child environment, so real execution refuses the run",
        trigger=_job(envvars="A=1"),
    ),
    _row(
        surface="preflight_code",
        member="global-substitution",
        klass=REFUSED,
        cite="runner_preflight._execution_input_preflight, DL-240",
        effect="a $$NAME site on an exec_ field is carried but never substituted, so"
        " the literal text would be used; real execution refuses the run",
        trigger=_job(command="echo $$AUDIT_GLOBAL"),
    ),
    _row(
        surface="preflight_code",
        member="chk-files",
        klass=REFUSED,
        cite="runner_preflight._execution_input_preflight, DL-240",
        effect="chk_files on a non-BOX job is carried but the pre-start disk-space"
        " gate is never evaluated, so real execution refuses the run",
        trigger=_job(chk_files="1"),
    ),
    _row(
        surface="preflight_code",
        member="machine",
        klass=REFUSED,
        cite="runner_preflight._machine_preflight, DL-49",
        effect="a job whose machine does not resolve to this host refuses the run:"
        " there is no remote fabric",
        trigger=FOREIGN_ESTATE,
    ),
    _row(
        surface="preflight_code",
        member="machine-mixed",
        klass=SUPPORTED,
        cite="runner_preflight._machine_preflight, DL-49",
        effect="a pool with some members here and some elsewhere runs here under"
        " local-eligible, with a warning that pool placement was ignored",
        trigger=_placed("POOL", LOCAL_MACHINE, FOREIGN_MACHINE, POOL_MACHINE),
    ),
    _row(
        surface="preflight_code",
        member="calendar",
        klass=REFUSED,
        cite="runner_preflight._calendar_preflight, DL-56",
        effect="a calendar the scheduler cannot read or that can never fire refuses the run",
        trigger=_job(date_conditions="1", run_calendar="MISSING"),
    ),
    _row(
        surface="preflight_code",
        member="timezone",
        klass=REFUSED,
        cite="runner_preflight._timezone_preflight, SEM-35",
        effect="a timezone name the SEM-35 ladder cannot resolve refuses the run",
        trigger=_job(
            date_conditions="1",
            days_of_week="all",
            start_times='"08:00"',
            timezone="Mars/Olympus",
        ),
    ),
    _row(
        surface="preflight_code",
        member="known-unsupported",
        klass=SUPPORTED,
        cite="lint.rule_known_unsupported, DL-53, DL-466",
        effect="requested inert attributes warn once per job attribute across jobs and once per other record and attribute (DL-530); neutral values stay quiet",
        trigger=_job(n_retrys="2", job_type="b", command=None),
    ),
    _row(
        surface="preflight_code",
        member="n-retrys",
        klass=REFUSED,
        cite="runtime_policy.job_policy",
        effect="retry counts outside 0 through 20 refuse (DL-466)",
        trigger=_job(n_retrys="21"),
        quiet=_job(n_retrys="0"),
    ),
    _row(
        surface="preflight_code",
        member="skeleton-cycle",
        klass=SUPPORTED,
        cite="runner_preflight._skeleton_cycle_preflight, DL-13",
        effect="a cycle in the AND-success skeleton is legal AutoSys; it warns and"
        " disables `plan` rather than refusing the run",
        trigger=_estate(
            MACHINE_BLOCK,
            "insert_job: A\njob_type: c\ncommand: true\nmachine: M0\ncondition: s(B)",
            "insert_job: B\njob_type: c\ncommand: true\nmachine: M0\ncondition: s(A)",
        ),
    ),
) + (
    _row(
        surface="preflight_code",
        member="job-type",
        klass=REFUSED,
        cite="runner_preflight._job_type_preflight",
        reachable=False,
        effect="a job_type with no adapter refuses the run; no JIL reaches this gate,"
        " because lowering already refuses every type outside CMD/BOX/FW",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="preflight_code",
        member="oracle",
        klass=REFUSED,
        cite="runner_preflight._oracle_preflight",
        reachable=False,
        effect="an oracle that will not construct over this catalog refuses the run;"
        " no JIL reaches this gate, because lowering builds no such catalog",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
)


#: What each mode does to the bucket, per `capacity.requirement_demand`.
DEMAND_ROWS: tuple[Row, ...] = (
    _row(
        surface="demand_mode",
        member="acquire",
        klass=SUPPORTED,
        cite="DL-50, capacity.requirement_demand",
        effect="the start HOLDS its units until the release policy gives them back;"
        " a bucket short of them queues the job in QUE_WAIT",
        trigger=_job("insert_resource: R0\nres_type: R\namount: 4", resources="(R0, QUANTITY=1)"),
    ),
    _row(
        surface="demand_mode",
        member="gate",
        klass=SUPPORTED,
        cite="DL-50, capacity.requirement_demand",
        effect="a threshold check only (res_type T): the level is read, nothing is held"
        " and so nothing is ever released",
        trigger=_job("insert_resource: R0\nres_type: T\namount: 4", resources="(R0, QUANTITY=1)"),
    ),
)

MACHINE_VERDICT_ROWS: tuple[Row, ...] = (
    _row(
        surface="machine_verdict",
        member="local",
        klass=SUPPORTED,
        cite="DL-49, DL-52",
        effect="the job's machine resolves to a name this runner answers to, so it runs here",
        trigger=LOCAL_ESTATE,
        quiet=FOREIGN_ESTATE,
    ),
    _row(
        surface="machine_verdict",
        member="foreign",
        klass=SUPPORTED,
        cite="DL-49, DL-52",
        effect="the job's machine resolves elsewhere; the verdict is modelled and"
        " `preflight_code:machine` is the ERROR it becomes -- one behaviour, read"
        " once as a verdict and once as a refusal",
        trigger=FOREIGN_ESTATE,
        quiet=LOCAL_ESTATE,
    ),
    _row(
        surface="machine_verdict",
        member="mixed",
        klass=SUPPORTED,
        cite="DL-49",
        effect="a pool with members on both sides; the machine policy decides whether it runs here",
        trigger=_placed("POOL", LOCAL_MACHINE, FOREIGN_MACHINE, POOL_MACHINE),
        quiet=LOCAL_ESTATE,
    ),
    _row(
        surface="machine_verdict",
        member="error",
        klass=REFUSED,
        cite="runner_preflight.resolve_machine, DL-49",
        effect="a machine definition the resolver cannot read -- no type, an empty pool,"
        " a nested or undefined member -- is refused, never guessed",
        trigger=_placed("BADPOOL", "insert_machine: BADPOOL\ntype: v"),
        quiet=LOCAL_ESTATE,
    ),
)


# ----------------------------------------------- wrapper, calendar and literal forms

WRAPPER_OUTCOME_ROWS: tuple[Row, ...] = (
    _row(
        surface="wrapper_outcome",
        member="exited",
        klass=SUPPORTED,
        cite="runner-design ss6, wrapper-protocol ss3, SEM-09",
        effect="the command ended on its own; the raw exit code goes to the oracle and"
        " SEM-09 decides the verdict",
        trigger="wrapper=exited",
    ),
    _row(
        surface="wrapper_outcome",
        member="signaled",
        klass=SUPPORTED,
        cite="runner-design ss6, DL-41a",
        effect="the command was killed by a signal; the engine injects STATUS TERMINATED"
        " because a kill actually happened",
        trigger="wrapper=signaled",
    ),
    _row(
        surface="wrapper_outcome",
        member="terminated",
        klass=SUPPORTED,
        cite="wrapper-protocol ss3, DL-424, DL-429",
        effect="the lifeline was lost, with the command's end inside observed; stopped{lifeline}"
        " follows the interruption rule: replace an idempotent attempt, hold a marked job"
        " or a run at its attempt limit, or preserve the oracle end",
        trigger="wrapper=terminated",
    ),
    _row(
        surface="wrapper_outcome",
        member="spawn_failed",
        klass=SUPPORTED,
        cite="runner-design ss6",
        effect="/bin/sh could never be spawned; the engine injects STATUS FAILURE and the"
        " run never started",
        trigger="wrapper=spawn_failed",
    ),
) + (
    _row(
        surface="wrapper_outcome",
        member="exited",
        facet="no-exit-code",
        klass=REFUSED,
        cite="runner_adapters.decode_spool_record, runner_adapters.outcome_from_status",
        effect="an 'exited' record whose exit_code is not an integer from 0 to 255 is refused"
        " by the spool reader and gives no outcome (DL-582), never anything a"
        " success-dependent downstream could consume",
        trigger="wrapper=exited",
        quiet="wrapper=signaled",
    ),
)


CAL_FORM_ROWS: tuple[Row, ...] = (
    _row(
        surface="cal_workday_form",
        member="all",
        klass=SUPPORTED,
        cite="SEM-36, DL-60",
        effect="the observed `all` serialization makes every day of the week a workday",
        trigger=_cal("condition: DAILY", "workday: all"),
        quiet=_cal("condition: DAILY", "workday: xxxxx.."),
    ),
    _row(
        surface="cal_workday_form",
        member="mask",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="the positional seven-character `{X|.}` mask reads Monday first",
        trigger=_cal("condition: DAILY", "workday: xxxxx.."),
        quiet=_cal("condition: DAILY", "workday: all"),
    ),
    _row(
        surface="cal_workday_form",
        member="codes",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="a comma list of two- or three-letter day codes; it is also the"
        " fallthrough form, so an unrecognized day is refused here",
        trigger=_cal("condition: DAILY", "workday: mo,tu,we,th,fr"),
        quiet=_cal("condition: DAILY", "workday: all"),
    ),
    _row(
        surface="cal_row_form",
        member="date",
        klass=SUPPORTED,
        cite="SEM-36, DL-58",
        effect="a bare date row fires at 00:00, the vendor's firing time for a job with"
        " no start_times of its own",
        trigger=_stmt("calendar: SC0\n01/01/2026"),
    ),
    _row(
        surface="cal_row_form",
        member="hh:mm",
        klass=SUPPORTED,
        cite="SEM-36",
        effect="a minute-grained time tail becomes the row's tick",
        trigger=_stmt("calendar: SC0\n01/01/2026 08:30"),
    ),
    _row(
        surface="cal_row_form",
        member="hh:mm:ss",
        klass=SUPPORTED,
        cite="SEM-36, DL-60",
        effect="the observed export's seconds tail is accepted and truncated to the"
        " minute, because ticks are minute-grained",
        trigger=_stmt("calendar: SC0\n01/01/2026 08:30:45"),
    ),
)


#: Every closed alternative set a Literal declares in the estate-facing
#: modules that no dedicated surface already owns. The fixture kind is
#: `site`: most of these are discriminators and shapes a JIL estate cannot
#: select directly, so the row names the declaring module instead. Each
#: row's quiet is a site in ANOTHER module: the detector reads what the
#: module declares, so the quiet has to be somewhere that declares none
#: of it -- `conditions.parse_condition` for a row whose own site is
#: `ir.*`, `ir.unquote_jil_value` otherwise.
LITERAL_ALT_ROWS: tuple[Row, ...] = (
    _row(
        surface="literal_alt",
        member="ProtectedRun.phase=stopping",
        klass=SUPPORTED,
        cite="DL-593",
        effect="identifies an attempt whose physical stop is already in progress",
        trigger="oracle_state.ProtectedRun",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ProtectedRun.phase=terminal",
        klass=SUPPORTED,
        cite="DL-593",
        effect="identifies a recorded outcome whose terminal step remains due",
        trigger="oracle_state.ProtectedRun",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="And.kind=and",
        klass=SUPPORTED,
        cite="SEM-03, ir-design ss3",
        effect="the discriminator that makes an AND node readable back from JSON",
        trigger="conditions.And",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="Or.kind=or",
        klass=SUPPORTED,
        cite="SEM-03, ir-design ss3",
        effect="the discriminator that makes an OR node readable back from JSON",
        trigger="conditions.Or",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="Paren.kind=paren",
        klass=SUPPORTED,
        cite="SEM-03, ir-design ss3",
        effect="the discriminator that keeps explicit grouping in the model",
        trigger="conditions.Paren",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="StatusAtom.kind=status",
        klass=SUPPORTED,
        cite="SEM-02, ir-design ss3",
        effect="the discriminator of a job-status atom",
        trigger="conditions.StatusAtom",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ExitCodeAtom.kind=exitcode",
        klass=SUPPORTED,
        cite="SEM-02, ir-design ss3",
        effect="the discriminator of an exit-code atom",
        trigger="conditions.ExitCodeAtom",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="GlobalAtom.kind=global",
        klass=SUPPORTED,
        cite="SEM-08, ir-design ss3",
        effect="the discriminator of a global-variable atom",
        trigger="conditions.GlobalAtom",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ExecSpec.kind=cmd",
        klass=SUPPORTED,
        cite="SEM-10, ir-design ss4",
        effect="the discriminator that selects the command exec spec",
        trigger="ir.ExecSpec",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="FwSpec.kind=fw",
        klass=SUPPORTED,
        cite="SEM-10, ir-design ss4",
        effect="the discriminator that selects the file-watcher exec spec",
        trigger="ir.FwSpec",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="CalendarIR.kind=standard",
        klass=SUPPORTED,
        cite="SEM-36, DL-36",
        effect="a calendar of date rows; `standard_days` reads it and `holcal` requires it",
        trigger="ir.CalendarIR",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="CalendarIR.kind=extended",
        klass=SUPPORTED,
        cite="SEM-36, DL-36",
        effect="a calendar of rules; `compile_calendar` reads it and refuses a standard one",
        trigger="ir.CalendarIR",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="CatalogIR.ir_version=0.4",
        klass=SUPPORTED,
        cite="ir-design ss4",
        effect="the IR version stamped on every catalog; a reader that meets another refuses",
        trigger="ir.CatalogIR",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="SlaSpec.kind=absolute",
        klass=SUPPORTED,
        cite="SEM-34, oracle.Oracle._slot_deadline",
        effect="an absolute must_*_times, 00:00-71:59, arms its alarm timer at the slot's"
        " must time (DL-253)",
        trigger="ir.SlaSpec",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="SlaSpec.kind=relative",
        klass=SUPPORTED,
        cite="SEM-34, oracle.Oracle._slot_deadline",
        effect="a relative `+n` must_*_times is what arms the alarm timer",
        trigger="ir.SlaSpec",
        quiet="conditions.parse_condition",
    ),
    _row(
        surface="literal_alt",
        member="PreflightItem.severity=ERROR",
        klass=SUPPORTED,
        cite="runner-design ss8",
        effect="the finding refuses the run",
        trigger="runner_preflight.PreflightItem",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="PreflightItem.severity=WARN",
        klass=SUPPORTED,
        cite="runner-design ss8",
        effect="the finding is printed and journaled, and the run goes ahead",
        trigger="runner_preflight.PreflightItem",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ResolvedTz.how=os",
        klass=SUPPORTED,
        cite="SEM-35",
        effect="the zone name resolved straight out of the OS database",
        trigger="timezones.ResolvedTz",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ResolvedTz.how=map",
        klass=SUPPORTED,
        cite="SEM-35, DL-62",
        effect="the name resolved through the estate's ujo_timezones alias table, chained"
        " at most five hops with an OS lookup per hop",
        trigger="timezones.ResolvedTz",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ResolvedTz.how=city",
        klass=SUPPORTED,
        cite="SEM-35",
        effect="the unique-city default, which applies ONLY when the estate supplied no"
        " alias table at all",
        trigger="timezones.ResolvedTz",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="ResolvedTz.how=posix",
        klass=SUPPORTED,
        cite="SEM-35",
        effect="a POSIX fixed-offset spelling, resolved without the zone database",
        trigger="timezones.ResolvedTz",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="TimerSpec.source=start_times",
        klass=SUPPORTED,
        cite="SEM-32, DL-260",
        effect="the ticks are the job's start_times, converted under dst-start-times",
        trigger="job_timer.TimerSpec",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="TimerSpec.source=start_mins",
        klass=SUPPORTED,
        cite="SEM-32, DL-260",
        effect="the ticks are the job's start_mins in every hour, converted under dst-start-times",
        trigger="job_timer.TimerSpec",
        quiet="ir.unquote_jil_value",
    ),
    _row(
        surface="literal_alt",
        member="TimerSpec.source=calendar",
        klass=SUPPORTED,
        cite="DL-58",
        effect="the ticks are calendar row times, 00:00 for a generated day, converted at"
        " fold=0 whatever dst-start-times says",
        trigger="job_timer.TimerSpec",
        quiet="ir.unquote_jil_value",
    ),
)


# ------------------------------------------------------------------ runtime

RUNTIME_ROWS: tuple[Row, ...] = (
    _row(
        surface="runtime",
        member="send-signal-not-running",
        klass=PROVISIONAL,
        cite="runner_stops.EngineStops.signal_refusal, DL-586",
        label="Q19b",
        sites=("runner_stops.EngineStops.signal_refusal#1",),
        protocol="Q19",
        effect="SEND_SIGNAL to a job with no running attempt is refused (job_not_running) and"
        " records nothing; no vendor sentence gives the answer",
        trigger=BASE_JIL,
        quiet=GLOBAL_JIL,
    ),
    _row(
        surface="runtime",
        member="send-signal-box",
        klass=PROVISIONAL,
        cite="runner_stops.EngineStops.signal_refusal, DL-586",
        label="Q19c",
        sites=("runner_stops.EngineStops.signal_refusal#1",),
        protocol="Q19",
        effect="SEND_SIGNAL to a box is refused (not_a_command); the vendor names command jobs"
        " only",
        trigger=_estate(BOX_BLOCK),
        quiet=BASE_JIL,
    ),
    _row(
        surface="runtime",
        member="member-arm-scope",
        klass=PROVISIONAL,
        cite="oracle.Oracle._w_box_disarms",
        label="Q3c",
        sites=("oracle.<module>#1", "oracle_writers.OracleWriters._w_box_disarms#1"),
        protocol="Q3c",
        effect="a box member's latched tick is scoped to the box run it was latched in",
        trigger=_job(BOX_BLOCK, box_name="BOX0", condition="s(BOX0)"),
        quiet=BASE_JIL,
    ),
    _row(
        surface="runtime",
        member="box-start-all-members-out",
        klass=PROVISIONAL,
        cite="SEM-11, oracle.Oracle._window_pass",
        label="Q15",
        sites=("oracle_cascade.OracleCascade._window_pass#1",),
        protocol="Q15",
        effect="a box whose start leaves no member in the run, every direct member on ice or"
        " no members, completes at its start; no vendor sentence names the case, and"
        " box-start-all-members-out=wait keeps it RUNNING",
        trigger=_job(BOX_BLOCK, box_name="BOX0", status="ON_ICE"),
        quiet=_job(BOX_BLOCK, box_name="BOX0"),
    ),
    _row(
        surface="runtime",
        member="idle-box-iced-member",
        klass=PROVISIONAL,
        cite="SEM-15, oracle_facts.RecomputeFacts",
        label="Q16",
        sites=("oracle_facts.RecomputeFacts._recompute#1",),
        protocol="Q16",
        effect="a box that is not running re-derives its status without an iced member that"
        " is out of the run, as it does without an INACTIVE one; no vendor sentence names an"
        " iced member there, and idle-box-iced-member=vote reads its status",
        trigger=_job(BOX_BLOCK, box_name="BOX0", status="ON_ICE"),
        quiet=_job(BOX_BLOCK, box_name="BOX0"),
    ),
    _row(
        surface="runtime",
        member="missed-tick-settlement",
        klass=SUPPORTED,
        cite="DL-591, oracle.Oracle.resume_schedules",
        effect="RESUME records the schedule slots missed through its downtime floor without running them",
        trigger=SCHEDULED_JOB,
        quiet=BASE_JIL,
    ),
    _row(
        surface="runtime",
        member="exclusion-only-compound",
        klass=PROVISIONAL,
        cite="autocal.compile_calendar, DL-59",
        label="Q8d",
        sites=(
            "autocal.compile_calendar#1",
            "autocal.compile_calendar#2",
        ),
        protocol=_CAL_PROTOCOL,
        effect="a compound rule with no inclusive leaf is evaluated literally as an include,"
        " which makes it near-universal",
        trigger=_cal("condition: XTUE|XWED"),
        quiet=_cal("condition: DAILY"),
    ),
    _row(
        surface="runtime",
        member="scan-horizon",
        klass=SUPPORTED,
        cite="autocal._SCAN_YEARS, job_timer._EXTENDED_SCAN_DAYS",
        bound="60 years",
        effect="a calendar that generates nothing within 60 years reads as exhausted;"
        " dormancy is proven within that bound only",
        trigger=_cal("condition: FEB#29 & MON"),
        quiet=_cal("condition: DAILY"),
    ),
    _row(
        surface="runtime",
        member="walk-cap",
        klass=REFUSED,
        cite="autocal.CompiledCalendar._walk",
        bound="366 days",
        effect="a W/P replacement that finds no valid day within 366 days is degenerate"
        " and refuses the calendar",
        trigger=_estate(
            MACHINE_BLOCK,
            JOB_BLOCK,
            "extended_calendar: EC0\ncondition: DAILY\nworkday: x......\n"
            f"holiday: W\nholcal: {HOLCAL_NAME}",
            STARVED_HOLCAL_BLOCK,
        ),
        quiet=_estate(
            MACHINE_BLOCK,
            JOB_BLOCK,
            "extended_calendar: EC0\ncondition: DAILY\nworkday: x......\n"
            f"holiday: S\nholcal: {HOLCAL_NAME}",
            STARVED_HOLCAL_BLOCK,
        ),
    ),
    _row(
        surface="runtime",
        member="empty-workday-mask",
        klass=REFUSED,
        cite="autocal.compile_calendar",
        effect="a W/P action with an all-non-workday mask has nowhere to walk and"
        " refuses the calendar before any day is generated",
        trigger=_cal("condition: DAILY", "non_workday: W", "workday: ......."),
        quiet=_cal("condition: DAILY", "non_workday: W", "workday: x......"),
    ),
    _row(
        surface="runtime",
        member="calendar-preflight-candidates",
        klass=SUPPORTED,
        cite="DL-57, runner_preflight._next_eligible_day",
        bound="732 candidates",
        effect="the eligible-day probe advances at most 732 candidates, not 732 days:"
        " a sparse calendar's 732 candidates can span decades, so the bound is on"
        " what was examined and not on the time it covered",
        trigger=_job(HOLCAL_BLOCK, date_conditions="1", run_calendar=f'"{HOLCAL_NAME}"'),
        quiet=_job(date_conditions="1", days_of_week="all"),
    ),
    _row(
        surface="runtime",
        member="preflight-date-basis-utc",
        klass=SUPPORTED,
        cite="DL-212, runner_preflight._preflight_local_day",
        effect="the calendar probes read the run anchor on the scheduler's own ladder:"
        " the JOB's local day, else the run-level base timezone, else UTC. Preflight and"
        " the engine name the same day",
        trigger=_job(
            HOLCAL_BLOCK,
            date_conditions="1",
            run_calendar=f'"{HOLCAL_NAME}"',
            start_times='"08:00"',
        ),
        quiet=_job(date_conditions="1", days_of_week="all", start_times='"08:00"'),
    ),
    _row(
        surface="runtime",
        member="preflight-no-start-skips-probe",
        klass=SUPPORTED,
        cite="DL-213, runner_preflight.preflight",
        effect="a preflight called with no run anchor takes now as the anchor, so the"
        " exhaustion and dormancy probes run on every call; a caller that wants a fixed"
        " answer passes a fixed anchor. The probe is day-granular: a last eligible day"
        " equal to the anchor's day passes even when its start times have passed",
        trigger=_job(HOLCAL_BLOCK, date_conditions="1", run_calendar=f'"{HOLCAL_NAME}"'),
        quiet=_job(date_conditions="1", days_of_week="all"),
    ),
    _row(
        surface="runtime",
        member="start-loop-cap",
        klass=SUPPORTED,
        cite="job_chart.start_verdict, DL-304",
        effect="at most 2 nested starts of one job: a re-trigger loop that closes inside one"
        " input, a job whose own completion satisfies its condition again or a cycle of such"
        " jobs, starts each job twice; a start nested inside two starts of the same job is"
        " refused with a START_REFUSED line instead of recursing without end. Starts that"
        " follow one another are never refused",
        trigger=_job(condition="s(J0)", status="ON_NOEXEC"),
        quiet=BASE_JIL,
    ),
    _row(
        surface="runtime",
        member="calendar-nesting-cap",
        klass=REFUSED,
        cite="autocal._parse_rule",
        bound="100 levels",
        effect="a rule nested deeper than 100 levels is refused; the bound is the"
        " parser's own recursion budget, not a documented vendor limit",
        trigger=_cal("condition: " + _nested("DAILY", 101)),
        quiet=_cal("condition: " + _nested("DAILY", 3)),
    ),
    _row(
        surface="runtime",
        member="unsized-capacity",
        klass=REFUSED,
        cite="runner_preflight._resource_preflight, DL-50",
        effect="preflight refuses a run over an unsized resource; a direct oracle caller"
        " bypasses that guard and runs unthrottled, and there the malformed values go"
        " quiet -- a malformed job_load reads as zero demand, a malformed priority as"
        " unset, and a malformed amount omits the bucket altogether",
        trigger=_job("insert_resource: R0\nres_type: R", resources="(R0, QUANTITY=1)"),
        quiet=_job(RESOURCE_BLOCK, resources="(R0, QUANTITY=1)"),
    ),
    _row(
        surface="runtime",
        member="calendar-row-seconds-truncation",
        klass=SUPPORTED,
        cite="autocal.standard_rows, DL-60",
        effect="a date row's seconds are dropped: ticks are minute-grained",
        trigger=_stmt("calendar: SC0\n01/01/2026 08:30:45"),
        quiet=_stmt("calendar: SC0\n01/01/2026 08:30"),
    ),
    _row(
        surface="runtime",
        member="sla-offset-broadcast",
        klass=SUPPORTED,
        cite="SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset",
        effect="one relative offset broadcasts to every start slot: the vendor's relative"
        " syntax is a single +minutes applied after each start time",
        trigger=_job(date_conditions="1", start_times='"08:00,12:00"', must_start_times='"+30"'),
        quiet=_job(date_conditions="1", start_times='"08:00,12:00"', must_start_times='"+30,+60"'),
    ),
)


ROWS: tuple[Row, ...] = (
    STATEMENT_ROWS
    + JOB_ATTR_ROWS
    + MACHINE_ATTR_ROWS
    + RESOURCE_ATTR_ROWS
    + XINST_ATTR_ROWS
    + GLOBAL_ATTR_ROWS
    + CALENDAR_ATTR_ROWS
    + VALUE_ROWS
    + COND_ROWS
    + CALENDAR_ROWS
    + SCENARIO_ROWS
    + PROFILE_ROWS
    + ADAPTER_ROWS
    + EVENT_SOURCE_ROWS
    + TRACE_MARKER_ROWS
    + PREFLIGHT_CODE_ROWS
    + DEMAND_ROWS
    + MACHINE_VERDICT_ROWS
    + WRAPPER_OUTCOME_ROWS
    + CAL_FORM_ROWS
    + LITERAL_ALT_ROWS
    + RUNTIME_ROWS
)
