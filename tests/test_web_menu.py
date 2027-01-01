"""The left menu is plain HTML (web/index.html) plus the groups that app.js builds from the tabs of a page (navBuild: Servers, Tunnels, Panel and Settings), and the title of every page is set in
app.js (INFO.<page> = [...]): a typo in a data-page makes an item that opens the dashboard and no browser test of ours would notice, so the files are read here. The Panel page (the owner's wish,
1.47.0: "when we click Panel, show everything as tabs") has a tab for each section of PasarGuard - General, Users, Hosts, Access, Core, Admins - and every tab of a pg_*.js file has a place in it.
The nodes of a PasarGuard panel are not a tab of the Panel page nor of Servers any more (1.48.0): they are in the window of the server they run on."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "nikatel" / "web"
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
APP = (WEB / "app.js").read_text(encoding="utf-8")
NAV = INDEX.split('<nav id="nav">', 1)[1].split("</nav>", 1)[0]
LINK = re.compile(r'<a data-page="([a-z0-9]+)"[^>]*>.*?<span>([^<]+)</span></a>', re.DOTALL)


def _titled_pages() -> set[str]:
    """The pages that have a title: the entries of the INFO object and the later `INFO.<page> = [...]` lines."""
    block = APP.split("const INFO = {", 1)[1].split("\n};", 1)[0]
    return set(re.findall(r"^  ([a-z0-9]+): \[", block, re.MULTILINE)) | set(re.findall(r"^INFO\.([a-z]+) = \[", APP, re.MULTILINE))


def _tabs(page: str) -> list[tuple[str, str]]:
    """The tabs of `SUB.<page> = [[key, label, ...], ...]` (the ones written as a list of lists, one tab to a line)."""
    block = APP.split(f"SUB.{page} = [", 1)[1].split("\n];", 1)[0]
    return re.findall(r'^\s*\["([a-z]+)", "([^"]+)"', block, re.MULTILINE)


def test_every_item_of_the_menu_opens_a_page_that_has_a_title():
    items = LINK.findall(NAV)
    assert [p for p, _ in items] == ["dashboard", "nodes", "tunnels", "pgpanel", "l2tp", "gamedns", "costs", "bot", "settings"]          # (1.69.378: PasarGuard, L2TP and the gaming DNS stand together, under the head "Services")
    lacking = [p for p, _ in items if p not in _titled_pages()]
    assert not lacking, f"items of the menu whose page has no title in app.js: {lacking}"


def test_the_panel_page_has_a_tab_for_each_section_of_pasarguard_in_the_order_of_the_owner():
    assert _tabs("pgpanel") == [("settings", "General"), ("users", "Users"), ("configs", "Configs"), ("admins", "Admins")]      # General (the settings of the panel) is the first one (the owner, 2026-10-14); Hosts, Access and Core are ONE tab, Configs (1.54.0)
    assert "PAGES.pgpanel = async () => { if (window.labLockNow && await labLockNow()) return; renderSub(); return PAGES.panels(); }" in APP          # (the lock of the Panel is the first thing it asks)
    assert "settings: SI.cog}" in APP and "cog: '<svg" in APP          # (and its icon is a cog wheel, not the sun of SI.gear)


def test_the_servers_page_has_no_nodes_tab_any_more_the_nodes_are_in_the_server_window():
    block = APP.split("const SUB = {", 1)[1].split("\n};", 1)[0]
    assert "pgnodes" not in block and "pgTabs.nodes" not in "".join(f.read_text(encoding="utf-8") for f in WEB.glob("pg_*.js"))


def test_the_old_pages_of_the_sections_still_open_their_tab():
    alias = APP.split("const NAV_ALIAS = {", 1)[1].split("};", 1)[0]
    for page, tab in (("pghosts", "configs"), ("pgaccess", "configs"), ("pgcore", "configs"), ("pgadmins", "admins")):
        assert f'{page}: "pgpanel/{tab}"' in alias
    assert 'const NAV_PN = {pghosts: "hosts", pgaccess: "groups", pgcore: "cores"};' in APP and "if (NAV_PN[page]" in APP          # (an old name opens the inner tab it used to be)
    assert 'panels: "pgpanel/users", configs: "pgpanel/users"' in APP          # (while the Configs list is off: the Users of the panels are the first tab of the Panel page)


def test_every_tab_a_pg_file_registers_has_a_place_on_the_panel_page_or_in_servers():
    subs = re.search(r"const PG_SUBS = \{(.*?)\};", APP, re.DOTALL)
    assert subs, "app.js has no PG_SUBS"
    placed = set(re.findall(r'"([a-z]+)"', subs.group(1)))
    registered = set()

    for f in WEB.glob("pg_*.js"):
        registered |= set(re.findall(r"pgTabs\.([a-z]+)\s*=", f.read_text(encoding="utf-8")))

    assert registered, "no pgTabs entry was found: the pattern is out of date"
    assert registered <= placed, f"tabs that no tab of the Panel page holds (they could not be opened): {sorted(registered - placed)}"


def test_the_groups_of_the_menu_are_built_from_the_tabs_of_their_pages():
    built = re.search(r'return \{nodes: of\("nodes"\), tunnels: of\("tunnels"\), settings: Object\.entries\(SET_TABS\)', APP)          # (1.69.378: the tabs of PasarGuard are no list of the menu any more - its item is one of the Services)
    assert built, "navTabs() no longer returns nodes, tunnels and settings"
    menu = {p for p, _ in LINK.findall(NAV)}
    assert {"nodes", "tunnels", "pgpanel", "settings"} <= menu
    assert re.search(r"^const SUB = \{\n  nodes: \[\[", APP, re.MULTILINE) and re.search(r"^  tunnels: \[\[", APP, re.MULTILINE) and "const SET_TABS = {" in APP


def test_go_takes_the_tab_the_menu_asks_for():
    assert re.search(r"function go\(page, tab\)", APP) and "navMark(true)" in APP and "function subSet(page, k)" in APP and "function tabSet(k)" in APP


def test_a_tab_that_is_switched_off_is_in_the_menu_grey_and_cannot_be_clicked():
    """The owner asked to see the rest of the tabs of Tunnels: Outbound is switched off (roadmap #92) and shows grey, like the Shop bot, instead of missing from the group."""
    assert '.map(t => [t[0], navPlain(t[1]), ic[t[0]] || SI.doc, t[3] === "off" ? "off" : t[3] === "act" ? "act" : false])' in APP
    assert 'class="nav-off" aria-disabled="true"' in APP and 'sub.querySelectorAll("a:not(.nav-off)")' in APP          # (and a click on it does nothing)
    assert "...(OUTBOUND_UI ? [[\"gateway\", \"🌉 Outbound\", INFO_GW]] : [])" in APP           # (Outbound has no tab at the moment: it is hidden, see the next test)


def test_the_old_foreign_and_iran_lists_are_out_of_the_project_and_the_lab_is_the_page_of_the_servers():
    """The owner (2026-10-14): "hide these two sections entirely - I mean take them out of the project, but let us have them in case we want them somewhere else". The Foreign and Iran lists are not
    tabs, not pages and not code of the panel any more (a copy of them is kept outside of the project); the Lab opens by itself, and a shortcut to a server (the dashboard, a diagnosis) opens its window on the Lab."""
    block = APP.split("const SUB = {", 1)[1].split("\n};", 1)[0]
    tabs = re.findall(r'^  nodes: \[(.*)\],$', block, re.MULTILINE)[0]
    assert '["foreign",' not in tabs and '["iran",' not in tabs          # (Foreign and Iran are kinds of profile, never tabs of the page)
    assert tabs.index('["lab",') < tabs.index('["add",')
    assert "PAGES.servers" not in APP and "srvManyGo" not in APP and "function addModal" not in APP and "window.addModal" not in APP          # the code of the old lists is gone, not hidden
    assert 'if (PAGES.lab) return PAGES.lab();' in APP and "lab.js) did not load" in APP          # (and a page that says so when lab.js did not load, never the old list)
    assert 'window.docOpen = (id, sec) => { go("nodes", "lab");' in APP and "state.tab = s.role" not in APP
    assert '"arch"' not in APP and "nav-arch" not in APP and "sub-arch" not in APP and "arch-tag" not in (WEB / "lab.css").read_text(encoding="utf-8")          # (no archive mark: there is no archive in the project)


def test_the_section_that_was_called_servers_is_called_lab_its_list_is_any_the_tags_and_add_profile_plus_at_the_end():
    """The owner (2026-10-14): "the Servers section is called Lab", "the profiles item is called any", "+ Add profile" as the last item, then "make me three categories: Marzban, PasarGuard, Iran". The group
    of the menu is Lab: Any (every profile), one item for each TAG (the three categories are there from the start, any tag he types joins them) and "+ Add profile" as the LAST item: a door to the add flow,
    an "act" of the tabs (no page and no tab of its own, never the open one)."""
    assert re.search(r'<a data-page="nodes"[^>]*data-short="Servers"', INDEX) and re.search(r'<span>Servers</span></a>', NAV) and "<span>Lab</span>" not in NAV
    assert re.search(r'^  nodes: \["Servers", ', APP, re.MULTILINE)
    block = APP.split("const SUB = {", 1)[1].split("\n};", 1)[0]
    tabs = re.findall(r'^  nodes: \[(.*)\],$', block, re.MULTILINE)[0]
    assert tabs.index('["lab", "All"') < tabs.index('["add", "＋ Add profile"') and '"act"]' in tabs and "Profiles" not in tabs.split('["add"', 1)[0]          # (the list first, Add profile at the end)
    assert '<i class="ic"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg></i><span>${esc(name)}</span>' in APP and "nav-ag" not in APP and "nav-act-k" not in APP          # ("+ Add profile": the + in front of its name, no arrow, no small group)
    assert "window.subAct = (page, k) =>" in APP and 'SUB[page].filter(x => x[3] !== "act")' in APP and "a.dataset.act ? subAct(a.dataset.page, a.dataset.sub)" in APP
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    assert 'SUB_ACT["nodes/add"] = () => { if (labOn()) labNewProfile(); else { LAB.pending = "newprofile"; go("nodes", "lab"); } };' in lab and 'document.getElementById("nav-sub-nodes")' in lab
    assert 'for (const t of labTags())' in lab and 'any.onclick = () => labGoKind("any")' in lab          # (one item for each tag, drawn from the tags the page read)
    assert 'const labTags = () => LAB.tags && LAB.tags.length ? LAB.tags : [];' in lab and "any.hidden = true;" in lab and 'h.onclick = () => labGoKind("any")' in lab          # (no category and no "All" before there is a profile: the menu is only + Add profile)
    assert lab.count("labNavSync();") >= 3          # (when the page is drawn, when a tab of the page is chosen, when the profiles were read in the background)
    assert 'if (k === "connect") labConnect(); else if (typeof k === "object") labAdd("new", k); else labAdd(); }' in lab          # (the page opens the add box once it is drawn, whichever way it was reached)
    css = (WEB / "lab.css").read_text(encoding="utf-8")
    assert ".nav-act" in css and ".nav-ag" not in css and ".nav-ak" not in css


def test_a_profile_is_added_in_one_box_with_no_tabs_that_asks_its_name_and_its_tag_any_unless_he_chooses_one():
    """The owner (2026-10-14): "first we add a profile; a box opens and asks its name and its tag; the default is any, but a tag with a name of my own can be chosen; Iran and Foreign are suggested", then "remove
    these tabs; remove adding several servers at once and Already in the panel; for the tag put only one box, and when the tag PasarGuard is chosen the settings of a PasarGuard node come"."""
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    assert "labChooser" not in lab and "labAddKind" not in lab and "labServerStep" not in lab          # (no choice of three kinds)
    assert "lab-addtabs" not in lab and "labSaveMany" not in lab and "labPickGo" not in lab and "Already in the panel" not in lab and "Several at once" not in lab          # (no tabs, no several-at-once, no already-in-the-panel)
    assert 'name="tag" id="lab-tag" onchange="labTagPick(this.value)"' in lab and 'Any (no profile)' in lab and "SERVER_FORM(null)" in lab and "labTagInput()" in (WEB / "app.js").read_text(encoding="utf-8")          # the old box of the Servers page, with one more field          # ONE Tag field: empty is Any, a datalist suggests
    assert 'all = [...new Set([...labTags(), ...(cur ? [cur] : [])])];' in lab          # the Profile field is a drop-down of every tag there is (and the open one)
    assert 'window.labTagPick = v => {' in lab and 'const on = labIsPgTag(v)' in lab          # a PasarGuard profile brings the install options of a PasarGuard node
    assert "const labRoleOf = " in lab and "labRoleOf(f.get(\"tag\"))" in (WEB / "app.js").read_text(encoding="utf-8") and "tag: String(f.get(\"tag\")" in (WEB / "app.js").read_text(encoding="utf-8")          # the tags Iran / Foreign say where a new server is; the tag goes to the API
    assert "window.labSetTag = " in lab and 'Move to profile…' in lab and '`/api/profiles/${id}/tag`' in lab          # a tag can be changed from the ⋯ menu


def test_the_pasarguard_node_settings_need_a_connected_pasarguard_panel_and_a_click_says_why():
    """The owner (2026-10-14): "this option is active when we have added a PasarGuard panel". Choosing the tag PasarGuard asks for a PasarGuard panel first when none is connected: it says why and leads to
    connecting one - with the API key, or a username and password, the same screen the locked Panel item leads to - and once one is connected the node settings come."""
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    assert "const labHasPg = () => !!(window.pgSrvPanels && pgSrvPanels().length);" in lab
    assert "window.labAddNode = () => { if (labHasPg()) labNodePanel(); else labPgFirst(); };" in lab          # (asking for the node settings without a panel says why)
    assert "window.labConnect = () => labNodePanel(true);" in lab and "state.labOnly = only === true;" in lab          # (only the panel is asked for: no node)
    assert "if (state.labOnly) { state.labOnly = false; closeModal(); refresh(); return false; }" in lab          # (and once it is connected the option is live)
    assert 'if (labOn()) labConnect(); else { LAB.pending = "connect"; go("nodes", "lab"); }' in lab          # (the locked Panel item leads to the same screen)
    assert "state.panelsCache = r; labLockSet(" in lab          # (the background look keeps the list of panels the option reads)
    assert "labTagDraft.v = \\'\\'; labAdd()" in lab          # (Back from the node settings does not jump into them again)


def test_nothing_puts_the_servers_the_panel_already_has_on_the_lab_by_itself():
    """The owner (2026-10-14): "I did not say to move the cards, I only said to bring the information of the servers"; later he removed the Already in the panel list too. No step of an upgrade puts a SERVER on
    the page: only the nodes of a connected PasarGuard panel come by themselves."""
    db = (WEB.parent / "db.py").read_text(encoding="utf-8")
    assert "backfill" not in db and "auto_all" in db


def test_the_section_that_was_called_tunnels_is_called_network_and_the_cdn_is_its_last_tab():
    """The owner (2026-10-14): "this section's name becomes Network"; 2026-10-17: "bring the CDN down, under the Tunnel Doctor" (it was the first tab for three days, above the Tunnel manager): the tabs are the
    Tunnel manager, the Tunnel Doctor, the CDN. A shortcut still names the tab it wants (go(page, tab)): a first draw of another tab must never land over the one it wanted."""
    assert '<span>Network</span>' in NAV and 'data-short="Network"' in INDEX and "<span>Tunnels</span>" not in NAV
    assert re.search(r'^  tunnels: \["Network", ', APP, re.MULTILINE)
    block = APP.split("const SUB = {", 1)[1].split("\n};", 1)[0]
    tabs = re.findall(r'^  tunnels: \[(.*)\],?(?:      //.*)?$', block, re.MULTILINE)[0]
    assert tabs.index('["list", "⇄ Tunnel manager"') < tabs.index('["repairs"') < tabs.index('["dns", "🌐 CDN"') < tabs.index('["gateway"')
    assert not re.search(r"""go\((['"])tunnels\1\)""", APP), "go('tunnels') with no tab: name the tab"
    assert 'actions: "tunnels/repairs"' in APP


def test_the_panel_item_is_locked_only_while_no_panel_is_connected_and_says_why_when_it_is_clicked():
    """The owner (2026-10-14): "we have a panel now, it must not be locked; the lock is for when no panel is connected". The lock is in go() (every way into the Panel passes there), in the Panel
    page itself (a reload on it) and on the menu (a grey item that still answers a click). It follows the list of panels - a panel that is connected - and NOT the nodes on the Lab page."""
    assert 'if (page === "pgpanel" && window.labLocked && labLocked()) { labLockMsg(); return; }' in APP
    assert "PAGES.pgpanel = async () => { if (window.labLockNow && await labLockNow()) return;" in APP
    assert "if (window.labLockSync) labLockSync();" in APP
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    assert "window.labLocked = () => false;" in lab and "window.labNewProfile = () =>" in lab and "Start with a profile" in lab and 'document.getElementById("demo-pill")' in lab          # (the public demo has no panel to connect: its Panel page stays open)
    assert 'a.classList.toggle("nav-lock", lock)' in lab
    sync = lab.split("window.labLockSync", 1)[1].split("window.labLockNow", 1)[0]
    assert 'api("/api/panels")' in sync and "(r.panels || []).length > 0" in sync          # a panel is connected: it is in the list of panels
    assert "if (pnl) labLockSet((pnl.panels || []).length > 0);" in lab and "labLockSet(LAB.profiles.some(" not in lab and 'p.kind === "node")' not in sync          # (a node profile has nothing to do with it)
    assert "labLockSet(true);      // (a panel is connected" in lab          # (connecting one opens the item at once)
    css = (WEB / "lab.css").read_text(encoding="utf-8")
    assert "nav a.nav-lock" in css and "pointer-events" not in css.split("nav a.nav-lock", 1)[1].split("}", 1)[0]          # (unlike a switched-off item, a click on it must arrive)


def test_the_lab_has_the_cards_and_icons_of_the_old_list_and_one_menu_in_place_of_many_buttons():
    """The owner (2026-10-14): "the model of the cards and their icons as before, only the contents of the columns new", "the flags as before, for my Iran servers too", "instead of many buttons"
    (the picture of a single ⋯ menu), "much more compact"."""
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    css = (WEB / "lab.css").read_text(encoding="utf-8")
    assert '<table class="tbl lift srv-tbl joined lab-tbl">' in lab and "${SRV_IC}</i>" in lab and 'class="srv-ic"' in lab          # the table, the server icon and the flag of the old list
    assert 'cc = s.role === "iran" ? "ir"' in lab and "has-flag" in lab                                                        # Iran has its flag too
    assert ".lab-root" in css and not re.search(r"^\.lab \{", css, re.MULTILINE)                                              # (".lab" is hidden by the fluid layer on a narrow window)
    assert "const labKebab" in lab and lab.count("labKebab(") >= 4 and "window.labMenu = " in lab and "const two = false" in lab         # one menu, always ONE column (the owner)
    assert "labIt(\"Delete server…\"" in lab and "danger: true" in lab and ".lab-mi.danger" in css                         # the dangerous item is last and red
    assert 'class="sm abtn' not in lab and "wtools" not in lab                                                                # no row of buttons, no tiles of tools
    assert "const labTags = " in lab and '["any", ...labTags()]' in lab                                                       # the tabs are the tags: Any, then Marzban, PasarGuard, Iran and every other tag
    assert ".lab-bar { container: labbar" in css and "flex-wrap: nowrap" in css.split(".lab-bar {", 1)[1].split("}", 1)[0]    # the bar is one row at every width
    assert [k for k, _ in re.findall(r'\["(overview|node|monitor|tools)", "(\w+)"\]', lab.split("const LAB_SECS", 1)[1].split("\n", 1)[0])] == ["overview", "node", "monitor"]


def test_the_lab_files_are_loaded_and_versioned_like_the_others():
    index, main = INDEX, (WEB.parent / "main.py").read_text(encoding="utf-8")
    assert '<script src="/static/lab.js"></script>' in index and '<link rel="stylesheet" href="/static/lab.css">' in index
    assert index.index("/static/app.js") < index.index("/static/pg_nodes.js") < index.index("/static/lab.js")          # (the Lab uses the helpers of app.js and the Node view of pg_nodes.js)
    assert '"lab.js"' in main and '"lab.css"' in main
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    assert "PAGES.lab = async () =>" in lab and "window.labOn = " in lab and "window.labWinHtml = " in lab and "window.labWtab = " in lab


def test_the_lab_names_the_button_add_server_has_a_plus_beside_the_tabs_and_the_logos_of_the_panels():
    """The owner (2026-10-14): the button is "Add server"; "a + beside the other profiles" (the tabs) makes a new profile (category); the emoji of PasarGuard is the winged lion, of Marzban the barbed wire; the menu of
    a node is grouped - only the important ones (Log, Edit, Restart, Disable) are not, and they stand in ONE ROW."""
    lab = (WEB / "lab.js").read_text(encoding="utf-8")
    css = (WEB / "lab.css").read_text(encoding="utf-8")
    assert 'aria-label="Add server"' in lab and '＋ Add server</button>' in lab and 'labModal("<b>Add a server</b>"' in lab
    assert 'onclick="labAddTag()"' in lab and "window.labAddTag = " in lab and '"/api/profiles/tags"' in lab and ".lab-ib" in css and "segmented control" in css
    assert (WEB / "logos" / "pasarguard.png").is_file() and (WEB / "logos" / "marzban.png").is_file() and "const labLogo = " in lab and "labLogo(k)" in lab and "labLogo(t)" in lab and ".lab-logo" in css
    assert "const I = d => `<svg" in lab and 'class="lab-mic"' in lab and ".lab-menu.flat" in css and 'it("Delete the node…"' in lab          # the node menu: one column, an icon before each item, a line between the groups
    assert "window.labRenameTag = " in lab and "window.labDeleteTag = " in lab and "ncc ? \"has-flag\"" in lab          # a profile can be renamed and deleted from beside the tabs; every row shows the flag of its server


def _web(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def test_the_top_of_the_panel_page_is_one_row_that_only_switches_and_general_adds_edits_and_removes():
    """The owner, 2026-10-15: "in Users put all of it in one row; here only switch between the PasarGuard panels; edit and add only from General"."""
    assert 'const pnManage = () => state.page !== "pgpanel" || sub("pgpanel") === "settings";' in APP
    assert 'list = manage ? every : every.filter(x => x.type === "pasarguard")' in APP                      # outside General: the PasarGuard panels only
    bar = APP.split("const pnBar = (list, cur, row2, mode = ", 1)[1].split("/* outside General the strip", 1)[0]
    assert 'if (pick) return' in bar and 'id="pn-ctl"' in bar and 'const acts = pick ? "" : `<span class="lab-tabact">' in bar            # the bar that only switches has no + and no bin: they are built only outside it
    assert 'onclick="pnDel(${curP.id}' in bar and 'class="lab-ib"' in bar and "pn-b-edit" not in APP                                      # the bin takes the open panel off the list; there is no edit button (the API key pill opens the edit window)
    facts = APP.split("const facts = ", 1)[1].split("pnBar(list, p.id", 1)[0]
    assert "pnEditWin()" not in facts and "pnAuthPill(p)" in facts and "pnCheck(" not in facts and "pn-b-chk" not in facts and 'manage ? facts : "", manage ? "manage" : "pick"' in APP          # Check now and Edit: General only    assert "function pnFuse()" in APP and "slot.replaceChildren(...bars.childNodes)" in APP and "pnFuseWatch();" in APP
    assert 'body.querySelector(".pg-bar:not(.pg-usage .pg-bar)")' in APP and "slot.append(tool)" in APP                 # the own bar of Access, Core, Admins and Hosts goes up too (not the range bar of Usage)
    assert "pnFuse();" in APP.split("async function pnUsersLoad", 1)[1].split("async function pnHostsLoad", 1)[0]    # the list is measured after the controls moved up
    assert "pnFuse();" in APP.split("async function pnHostsLoad", 1)[1].split("window.hpCount", 1)[0]
    common = _web("pg_common.js")
    assert common.count("pnFuse()") == 3 and 'pn.tab === "usage" ? "" : pgBars()' in common                      # every paint of a tab moves its strip up; Usage carries its tab buttons in its own bar
    assert "pgBar(`${pnTabBtns()}`," in _web("pg_usage.js")
    css = _web("app.css")
    assert "html body #page .pn-ctl > .toolbar { display: contents !important; }" in css and "html body #page .pn-bar.pn-pick .pn-one { flex-wrap: nowrap; }" in css
    assert "html body #page .pn-facts button .bt { display: none; }" in css                                           # the buttons of General are icons


def test_one_window_makes_a_whole_kind_of_account_and_the_three_tabs_open_it():
    """The owner, 2026-10-15: "to make an account we only choose its kind and the panel builds it": the inbound (Core), the group (Access) and the host (Hosts) in one step."""
    js = _web("pg_kinds.js")
    for fn in ("pgKindNew", "pgKindPick", "pgKindCheck", "pgKindMake", "pgKindScan", "pgKindBtn"):
        assert f"window.{fn} = " in js, fn
    assert 'pgApi(id, "/kinds")' in js and '"/kinds/plan"' in js and '"/kinds/make"' in js and "confirm: restart || p.needs_confirm" in js
    for tab in ("pg_access.js", "pg_cores.js", "pg_hosts.js"):
        assert "pgKindBtn()" in _web(tab), tab
    assert '<script src="/static/pg_kinds.js"></script>' in INDEX and '<link rel="stylesheet" href="/static/pg_kinds.css">' in INDEX
    main = (WEB.parent / "main.py").read_text(encoding="utf-8")
    assert '"pg_kinds.js"' in main and '"pg_kinds.css"' in main
    assert 'html body #modal .pg-kind-chip.on' in _web("pg_kinds.css")
    assert 'name="template" checked' in js and "const pgKindTplSync" in js and "b.template = f.elements.template.checked" in js       # the user template is a tick of the same form (taken out and brought back on 2026-10-15)
    assert "More (everything here is chosen for you)" in js and "<details class=\"pg-kind-adv\">" in js and "const pgKindFill = auto =>" in js and "Chosen for you:" in js      # (1.53.2, 1.55.0) only the protocol is asked (chips, or a pasted link): the details are folded and filled with what was chosen
    assert "required" not in js.split("pgKindDraw() {", 1)[1].split("window.pgKindPick", 1)[0]


def test_the_list_of_servers_has_an_ip_column_in_place_of_the_state_column_and_shows_the_traffic_right():
    """The owner, 2026-10-15: "remove this column" (State · last 24 h), "a column with the IP of the servers instead", "show the numbers of the traffic right"."""
    lab = _web("lab.js")
    assert "State · last 24 h" not in lab and "labStateHtml" not in lab and "labGreTag" not in lab and "labCells" not in lab and "LAB.strips" not in lab
    assert '<th data-prio="1" data-min="168">IP</th>' in lab and 'class="lab-ip mono ip-copy" data-ip="${esc(s.host)}" onclick="event.stopPropagation(); labCopyIp(this)"' in lab and 'const addr = d ? d.address : p.address' in lab          # (an address is copied by a click; a node shows no port)
    assert "/api/profiles/strips" not in lab                                                         # the list does not ask for the strips any more
    assert lab.count('<col style="width:') == 7 and "Bandwidth Mbit/s" in lab and "const labRate = v =>" in lab and "const labCap = s =>" in lab
    assert ".lab-ip {" in _web("lab.css")


def test_outbound_and_the_shop_bot_are_hidden_for_now_and_come_back_with_one_switch_each():
    """The owner, 2026-10-15: "do not show the Outbound and the Shop bot in the panel until we get to them later". Not grey: not there."""
    assert "const OUTBOUND_UI = false;" in APP and "const SHOPBOT_UI = false;" in APP
    assert re.search(r'<a data-page="bot"[^>]* hidden[ >]', INDEX)                 # (the item is in the page but hidden: no flash before the script runs)
    assert """document.querySelectorAll('#nav a[data-page="bot"]').forEach(a => { a.hidden = !SHOPBOT_UI; });""" in APP
    assert '(page === "bot" && !SHOPBOT_UI)' in APP and "if (SHOPBOT_UI) SB_TABS.forEach" in APP                      # (not reachable, not found by the search of the dashboard)
    assert "nav#nav a[hidden] { display: none !important; }" in _web("app.css")


def test_the_account_type_button_is_not_shown_and_comes_back_with_one_switch():
    """The owner, 2026-10-15: "remove this completely" (the ＋ Account type button): the bars of Access, Hosts and Core ask pgKindBtn(), which answers nothing while PG_KINDS_UI is false."""
    js = _web("pg_kinds.js")
    assert "const PG_KINDS_UI = false;" in js and 'window.pgKindBtn = () => !PG_KINDS_UI || pnType() !== "pasarguard" ? "" :' in js


def test_the_templates_are_a_tab_of_general_not_of_access():
    """The owner, 2026-10-15: "move this part (Templates) to the General tab"."""
    subs = re.search(r"const PG_SUBS = \{(.*?)\};", APP, re.DOTALL).group(1)
    assert 'settings: ["usage", "settings", "templates"]' in subs and '"templates"' not in subs.split("settings:")[0]          # (and Access is gone: its groups are in Configs)


def test_hosts_access_and_core_are_one_section_called_configs_with_an_add_tab_first():
    """The owner, 2026-10-15: "make these three sections one, so that we can easily add an account to the panel" (Hosts, Groups, Core Configs)."""
    tabs = _tabs("pgpanel")
    assert [k for k, _ in tabs] == ["settings", "users", "configs", "admins"], tabs
    subs = re.search(r"const PG_SUBS = \{(.*?)\};", APP, re.DOTALL).group(1)
    assert 'configs: ["kinds", "hosts", "groups", "cores"]' in subs and "hosts: [" not in subs.replace("configs:", "") and "access:" not in subs and "core:" not in subs
    js = _web("pg_kinds.js")
    assert 'window.pgTabs.kinds = {label: "Add"' in js and "function pgKindFormHtml(inline)" in js and 'state.build = "kinds"' in js
    assert "configs: SI.cpu" in APP


def test_the_menu_of_a_node_row_is_the_menu_of_the_node_window_in_one_column_with_groups():
    """The owner, 2026-10-15: "make this one like the other: in one column with groups" - the row of a node had a short menu without icons."""
    lab = _web("lab.js").split("function labNodeParts(", 1)[1].split("/* a section is drawn", 1)[0]
    assert 'ctx === "row" ? labItem(' not in lab and "ctx === \"row\" ? []" not in lab                                  # no short row version of any item any more
    assert 'labIt("Overview", "overview"' in lab and 'labIt("Check now", "check"' in lab and 'labSubItem("Move to profile", "tag", labMoveItems(p.id))' in lab      # (a row: the profile's own items first, with icons)
    for item in ("Log", "Usage", "Resources", "Latency", "Certificate…", "Edit…", "Restart…", "Resync users…", "Reset counters…", "Update the node…", "Update Xray…", "Update geo files…", "Off the page", "Delete the node…"):
        assert f'it("{item}"' in lab or f'labIt("{item}"' in lab or 'it(off ? "Enable…" : "Disable…"' in lab, item
    assert lab.count("labSubItem(") == 4 and 'labSubItem("Monitor", "monitor", mon)' in lab and 'labSubItem("Manage", "manage", mng)' in lab and 'labSubItem("Update", "up", upd)' in lab      # (the flyouts: only Edit and Restart stand on their own)


def test_the_first_page_asks_the_name_of_the_profile_in_its_own_card():
    """The owner, 2026-10-15: "when Add profile is pressed, ask a name for the profile tag in this same page"."""
    lab = _web("lab.js")
    assert 'const card = document.querySelector(".lab-first-card");' in lab and "Name of the new profile" in lab and 'onsubmit="return labNewProfileGo(event)"' in lab
    assert ".lab-first-form {" in _web("lab.css")


def test_the_core_tab_is_cards_like_pasarguard_with_no_chips_bar():
    """The owner, 2026-10-15: "remove this core section and bring PasarGuard's" (the cores as cards, a search, a way between cards and table)."""
    js = _web("pg_cores.js")
    assert "function pgCoresCardsHtml()" in js and "window.pgCoresBack = async () =>" in js and 'oninput="pgCoresQ(this.value)"' in js and "<b>Cores</b>" not in js.split("function pgCoresBarHtml()", 1)[1].split("function pgCoresCardsHtml", 1)[0]
    assert "st.list.length === 1) st.coreId" not in js                      # (one core is no longer opened at once: the cards come first)
    assert ".pg-core-card {" in _web("pg_cores.css")


def test_the_ui_kit_is_the_last_stylesheet_and_holds_the_buttons_fields_and_menus_of_the_owners_sheet():
    """The owner, 2026-10-15: "rebuild every element and button with this theme, and everything you build later too" (docs/design/ui-kit.md)."""
    index, kit = _web("index.html"), _web("uikit.css")
    assert index.rindex('href="/static/uikit.css"') > index.rindex('rel="stylesheet" href="/static/pg_usage.css"')           # loaded LAST: it only sets the look
    assert "uikit" in (WEB.parent / "main.py").read_text(encoding="utf-8")
    for part in ("button.pri", "button.danger", "button.ghost", ".tabs", ".lab-menu", "input:not([type=checkbox])", "--uk-blue", "--uk-ring"):
        assert part in kit, part
    assert "width:" not in kit and "height:" not in kit and "padding:" not in kit                  # the kit sets colour, border, shadow, radius - never a size or a place, so no page moves


def test_the_users_menu_and_every_opener_use_the_one_column_grouped_menu():
    """The owner, 2026-10-15: "all the options that open: this style, grouped, all in one column"."""
    users = _web("pg_users.js")
    assert 'onclick="nkMenu(this, pgUsersItems(), event)"' in users and "const pgUsersItems = () =>" in users
    assert "window.nkMenu = (btn, items, ev) =>" in _web("lab.js")


def test_the_add_tab_takes_a_pasted_link_and_picks_the_kind_of_it():
    """The owner, 2026-10-15: "ready configs to add, and my own config can be added too, very simple"."""
    js = _web("pg_kinds.js")
    assert 'id="pg-kind-link"' in js and "pgKindUseLink" in js and "const pgKindParseLink = text =>" in js
    kind_of = js.split("const pgKindLinkKind = p =>", 1)[1].split("const pgKindParseLink", 1)[0]
    for kid in ("shadowsocks", "vmess-ws-tls", "trojan-ws-tls", "trojan-tcp-pin", "vless-reality-vision", "vless-reality", "vless-xhttp-reality", "vless-xhttp-tls", "vless-ws-pin", "vless-httpupgrade-tls", "vless-tcp-http", "vless-mlkem"):
        assert f'"{kid}"' in kind_of, kid


def test_a_panel_page_without_a_panel_is_one_fixed_card_with_nothing_to_press():
    """The owner, 2026-10-15: "if no panel was added, the boxes stay" - and later "a fixed box, and remove the + Add a panel in General button from the middle of the page"."""
    app = _web("app.js")
    assert "const pnEmptyPage = () =>" in app and "pnEmptyPage()" in app
    page = app.split("const pnEmptyPage = () =>", 1)[1].split("const pnBar = ", 1)[0]
    assert '<div class="card pn-first fx-box">' in page and "No panel connected" in page and "button" not in page.split("`<div id=\"pn-body\" data-own>", 1)[1] and "Add a panel in General" not in app and "usr-tbl" not in page
    assert "if (!manage) pnFuse(); if (typeof fxFit === \"function\") fxFit(); return; }" in app


def test_the_core_cards_count_the_selected_ones_in_the_select_all_row():
    js = _web("pg_cores.js")
    assert 'id="pg-cores-cnt"' in js and 'cnt.textContent = `${k}/${(st.list || []).length}`' in js


def test_the_usage_tab_is_round_stats_in_sections_with_a_nodes_only_view():
    """The owner, 2026-10-15: "short, useful, packed; easy on the eye, like a round stats menu; a section with only the nodes' usage": rings and gauges on one screen, chips for the sections, a Nodes section."""
    js, css = _web("pg_usage.js"), _web("pg_usage.css")
    for part in ("function pgUsageNice(m)", "function pgUsageRingSvg(", "function pgUsageGaugeSvg(", "function pgUsageSparkSvg(", "const PGU_SECS = ", 'data-for="nodes"', 'data-for="ov"', "function pgUsageNodesSecHtml(", "window.pgUsageSec = ", 'class="pg-back"', "Busiest node", "Subscription apps", "Users over time", "Top users", "pg-usage-gl"):
        assert part in js, part
    assert "pgUsageFit" not in js and "pg-ukpi" not in js and "pg-usage-pair" not in js and "#pg-usage-cards" not in js
    assert ".main:has(.pg-usage) { overflow-y: auto; }" in css and ".pg-rcs {" in css and ".pg-ns {" in css and ".pg-useg button.on {" in css
    lab, labcss = _web("lab.js"), _web("lab.css")          # (the same day: the lamp of a server ignores a filtered address and the faults of the way to it)
    assert "const labLampTone = s =>" in lab and "labIssues(s).some(i => !i.path)" in lab and lab.count(", false, true);") == 7 and "gre: false, path: true, act: true});" in lab and "true, true);" in lab and lab.count('data-lamp="') == 3
    assert 'tr[data-lamp="bad"] { --lamp: #ff6b8b; }' in labcss and 'tr[data-lamp="warn"] { --lamp: #ffc44d; }' in labcss


def test_a_server_or_node_can_be_moved_to_any_profile_from_the_menu_or_by_dragging_its_row_onto_a_tab():
    """The owner, 2026-10-15: "a way to move a server to any profile we like"."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert 'labIt("Change tag…"' not in lab and lab.count('labSubItem("Move to profile", "tag", labMoveItems(p.id))') == 2             # (the row menu and the head of the node window)
    assert "window.labMoveTo = async (id, tag) =>" in lab and "/api/profiles/${id}/tag" in lab and 'class="lab-mv new" onclick="labMoveNew(${id})"' in lab
    assert lab.count("${labDragAttrs(p.id)}") == 3                                                      # (a server row, a node row, a row of what is gone)
    assert 'ondragover="labDropOver(event)"' in lab and 'ondrop="labDrop(event, this.dataset.k)"' in lab and 'labMoveTo(id, k === "any" ? "" : k)' in lab
    assert ".lab-mv-list {" in css and ".lab-kinds button.drop {" in css


def test_the_add_profile_box_is_small_and_offers_the_suggested_tags_and_a_pasarguard_profile_is_locked():
    """The owner, 2026-10-15: "make this box prettier, show the suggested tags" and "the PasarGuard profile cannot be deleted or renamed while its panel is connected"."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert 'const LAB_SUGGEST = ["Iran", "Foreign", "Marzban", "PasarGuard"]' in lab and "window.labNpFill = b =>" in lab and 'class="ghost lab-np-chip"' in lab
    assert 'showModal("<b>＋ Add profile</b>", labNpForm(false), "narrow")' in lab                                       # (a small box, not the wide one)
    assert ".lab-np .lab-np-in {" in css and ".lab-np .lab-np-chip {" in css
    assert 'const labTagLocked = t => labHasPg() && String(t).toLowerCase().startsWith("pasarguard")' in lab and lab.count("if (labTagLocked(cur)) {") == 2
    assert lab.count('${labTagLocked(cur) ? "disabled" : ""}') == 2                                                      # (the two buttons beside the tabs are off)


def test_deleting_a_node_asks_in_a_box_with_a_tick_that_also_deletes_it_from_the_pasarguard_panel():
    """The owner, 2026-10-15: "when we press Delete a box opens with a checkbox: if ticked, the node is deleted from the PasarGuard panel itself"."""
    app, nodes = _web("app.js"), _web("pg_nodes.js")
    assert "check = null, generate = true} = {}) {" in app and 'class="ask-check"' in app and "cb ? {checked: cb.checked} : true" in app          # (the tick is an option of the glass box; the answer is {checked}, or false on Cancel)
    branch = nodes.split('if (v === "delete") {', 1)[1].split("\n};", 1)[0]
    assert "Also delete the node from the PasarGuard panel itself" in branch and "r.checked" in branch
    assert branch.count('{method: "DELETE"}') == 3 and "/api/profiles/${prof.id}" in branch                          # (unticked: only the profile goes off the page; ticked: the panel's node first, then the profile)
    assert branch.index("await delPanel()") < branch.index("/api/profiles/${prof.id}")
    assert "if (!prof) {" in branch                                                                                   # (a node with no profile keeps the plain question)
    assert ".ask-check {" in _web("lab.css")


def test_a_pasarguard_profile_has_a_sync_button_beside_its_tabs_and_in_its_empty_page():
    lab = _web("lab.js")
    assert "window.labSyncNodes = async () =>" in lab and '"/api/profiles/sync"' in lab and lab.count("onclick=\"labSyncNodes()\"") == 2 and "${labSyncBtn(cur, IB)}" in lab


def test_deleting_a_server_that_carries_a_pasarguard_node_has_the_tick_in_its_own_box():
    """The owner, 2026-10-15: "when I press Delete server it did not bring the tick that deletes the node from the PasarGuard panel too"."""
    app, srv = _web("app.js"), _web("pg_srvnode.js")
    body = app.split("window.deleteServer = async (id, name) => {", 1)[1].split("window.forgetKey", 1)[0]
    assert "check: {label: `Also delete the node" in body and "alsoNode" in body and "pgSrvAfterDelete(name, nodes, alsoNode)" in body
    after = srv.split("window.pgSrvAfterDelete = async (sname, nodes, alsoNode) => {", 1)[1].split("/* ----", 1)[0]
    assert "if (alsoNode)" in after and "gconfirm" not in after          # (no second question: the tick of the first box says)


def test_a_server_that_carries_a_pasarguard_node_keeps_the_actions_of_the_node_in_its_menu():
    """The owner, 2026-10-15: "I did not say remove these capabilities" - the node was merged into the row of its server, and the Log, Usage, Certificate, Restart ... of the node were gone from the menu."""
    lab = _web("lab.js")
    row = lab.split("function labServerItems(p, s, ctx) {", 1)[1].split('/* "Move to a better Iran server', 1)[0]      # (since 1.69.133 one list for the row and for the window: the node's actions are in both)
    assert 'x.type === "pasarguard" && x.node_id != null' in row and 'labNodeParts({panel_id: pgn.panel_id, node_id: pgn.node_id})' in row and 'labSubItem("PasarGuard node", "box", [' in row
    assert "...nodeFly, gone, labSep, del]" in lab


def test_one_list_of_the_left_menu_is_open_at_a_time():
    """The owner, 2026-10-15: "two collapsible lists must not be open together: when I press Servers and Panel was open, it closes"."""
    app = _web("app.js")
    body = app.split("function navGroup(g, open, keep) {", 1)[1].split("\n}", 1)[0]
    assert 'if (open) document.querySelectorAll("#nav .nav-g").forEach(o => { if (o !== g && o.dataset.open === "1") navGroupSet(o, false, true); });' in body
    assert "function navGroupSet(g, open, keep) {" in app and "only the first stays" in app


def test_the_lab_looks_again_by_itself_so_a_new_server_does_not_stay_with_dashes():
    """The owner, 2026-10-15: "I added a normal server and it stayed like this" (dashes until the page was refreshed)."""
    lab = _web("lab.js")
    assert "labAutoT = setTimeout(() =>" in lab and "}, 30000); };" in lab and "const labUnread = s => s.enabled && s.online == null && !(s.facts && s.facts.cpu != null);" in lab and "!document.querySelector(\"#modal .modal\")" in lab      # (a full look every 30 s; a server that is busy or never read is followed every second and a half by patching its row - 1.58.0)
    assert "if (list.some(labWaiting)) labFollow(); else labSchedule();" in lab and "setTimeout(labFollowStep, 1500)" in lab


def test_fixed_boxes_names_only_buttons_disabled_without_items_and_the_server_icon_is_never_coloured():
    """The owner, 2026-10-15: "a fixed box" for the tunnels, every tab of the DNS page and the Doctor; "only their names"; disabled when there is nothing; "the icons of the servers never coloured: white, a quiet lamp behind them"; "the bar bigger, in the blue of the kit"."""
    app, css = _web("app.js"), _web("lab.css")
    tun = app.split("PAGES.tunnelsList = async () => {", 1)[1].split("applyQ(); fxFit();", 1)[0]
    assert '<div class="lbox tun-box fx-box">' in tun and "🔍" not in tun and '<span class="bt">Check all</span>' in tun and '<span class="bt">Restart all</span>' in tun
    assert '!list.length ? "disabled"' in tun and 'list.length ? "" : "disabled"' in tun and " is-empty" in tun
    assert "function fxFit()" in app and 'class="lbox full fx-box dns-box"' in app and 'class="card ap-tasks fx-box"' in app
    assert '!accounts.length ? "accounts"' in app and '!accounts.length && k !== "accounts" ? \'disabled title="Add an account first"\'' in app
    assert "html body #page .fx-box { height: calc(100vh - 290px)" in css and ".toolbar.is-empty :is(.tf-tabs, .tb-search)" in css and ".toolbar.joined .tf-tabs { align-self: center" in css
    assert "color: var(--text) !important" in css and "img.lab-logo { filter: grayscale(1)" in css and ".lab-lamp { display: block; width: 14px; height: 14px; border-radius: 50%;" in css and 'tr[data-lamp="warn"] { --lamp: #ffc44d' in css
    assert ".lab-cpu .bar { flex: 0 1 96px" in css and "linear-gradient(90deg, #0a62ff, #4aa8ff)" in css


def test_the_lab_table_has_no_serves_column_the_address_is_next_to_the_name_and_the_profile_has_its_own_column():
    """The owner, 2026-10-15: "remove Serves, put the profile tag there instead, and the IP in the column nearest to the name"."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert "lab-serves" not in lab and "labServes" not in lab and ">Serves<" not in lab
    assert '<th data-prio="0" data-fit="192">Name</th><th data-prio="1" data-min="168">IP</th><th data-prio="3" data-min="92" title="What is wrong with the server: GRE, the filter, a cut, a load ...">Problems</th><th data-prio="2" data-min="128" class="lab-ld">Load</th>' in lab
    assert lab.count("${labTagChip(p.tag, 1)}</b>") == 2 and "lab-prof" not in lab and "lab-tagp" not in lab
    assert "const labSub = s =>" in lab and "${labSub(s)}</div></div></td>" in lab
    assert ".lab-tbl .lab-tagc {" in css and ".lab-nm small .lab-busy" in css


def test_the_network_page_keeps_its_three_tabs_under_the_header_while_its_menu_list_is_open():
    """The owner, 2026-10-15: "Network opens with three tabs under the header"."""
    app = _web("app.js")
    assert 'const NAV_BAR_TOO = new Set(["tunnels"]);' in app and '&& !NAV_BAR_TOO.has(state.page) ? "1" : ""' in app


def test_the_profile_tabs_give_way_with_ellipsis_and_the_buttons_beside_them_stay_in_view():
    """The owner, 2026-10-15: long profile names pushed Add profile out of the bar; the tab boxes shrink (the name ends with "...") and the buttons stay."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert '<span class="lab-kn">${k === "any" ? "All" : esc(k)}</span>' in lab
    assert ".lab-bar .lab-ksw { flex: 0 1 auto; min-width: 0; }" in css and ".lab-bar .lab-tabact { flex: none; }" in css and ".lab-kinds .lab-kn { min-width: 0; overflow: hidden; text-overflow: ellipsis;" in css


def test_move_to_profile_is_a_flyout_and_a_plain_server_can_be_made_a_pasarguard_node():
    """The owner, 2026-10-15: "Move to profile opens another menu beside it with the profile names; choosing one moves the server"; "a server added under All: a move that makes it a PasarGuard node"; the lamp is behind the icon, the name a little to the right."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert "window.labSubOpen = (i, btn, focus) =>" in lab and "const labSubHtml = " in lab and "function labSubClose()" in lab and 'class="lab-chev">›</span>' in lab
    assert "window.labMenuPick = (i, j) =>" in lab and "labSubEl && labSubEl.contains(e.target)" in lab
    assert "const labMoveItems = id =>" in lab and 'labItem("＋ New profile…", () => labMoveNew(id))' in lab and "on: t.toLowerCase() === cur" in lab
    assert 'labIt("Make a PasarGuard node…", "box", () => labMakeNode(p.id)' in lab and "window.labMakeNode = async id =>" in lab and "labCanMakeNode(s)" in lab and "await pgSrvMake(s.id, s.name," in lab
    assert ".lab-menu.lab-submenu { z-index: 71" in css and ".lab-mi.has-sub .lab-chev" in css and ".lab-tbl td.name .lab-nmw { margin-left: 12px; }" in css
    assert "--lab-pad: 16px; --lab-dot: 14px; --lab-gap: 20px;" in css and "srv-ic::before" not in css


def test_the_server_row_shows_one_total_for_the_traffic_and_the_line_of_the_server_in_the_bandwidth_column():
    """The owner, 2026-10-19: "the traffic column only the total use, download and upload together". 2026-10-20: "the Bandwidth column: the overall bandwidth of the server, not what is used" (the port
    of the server): the speed its card reports or, when it does not say, the highest speed seen in the last week with a ≥; no live traffic in that column any more."""
    lab = _web("lab.js")
    used = lab.split("const labUsed = (rx, tx) =>", 1)[1].split("\n", 1)[0]
    assert "sum = (+rx || 0) + (+tx || 0)" in used and "one(sum)" in used and 'class="ta d"' not in used and 'class="ta u"' not in used and "since the server started" in used       # one number: both ways added, the two parts in the tooltip
    cap = lab.split("const labCap = s =>", 1)[1].split("\nconst labCapCell", 1)[0]
    assert "f.link_mbps" in cap and "extra" in cap and ".peak" in cap and "ge: true" in cap and "highest speed seen" in cap
    cell = lab.split("const labCapCell = (s, on) =>", 1)[1].split("\n", 1)[0]
    assert 'class="lab-trf lab-live"' in cell and 'c.ge ? "≥ " : ""' in cell and "LAB_AU" not in cell and "tx_mbps" not in cell and "rx_mbps" not in cell      # the line, never the traffic
    assert lab.count("${labCapCell(") == 2 and "labCapCell(srv, !!(srv && srv.enabled))" in lab and "labCapCell(s, on)" in lab      # the server rows and the rows of the PasarGuard nodes (the server they run on)

def test_the_server_list_is_in_the_alphabetical_order_of_the_names_and_a_country_groups_nothing(tmp_path):
    """The owner, 2026-11-22: "the server names must be in alphabetical order" (the list had put BOT, a German server, between FR and DE: every country together); since 1.69.144 a problem moves nothing; and a PasarGuard server shows the ordinary server icon (with its profile tag only)."""
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed here")

    lab = _web("lab.js")
    assert 'labLogo("PasarGuard")' not in lab and 'title="PasarGuard node">${SRV_IC}</i>' in lab      # (the lion is gone from the rows: the PasarGuard servers and nodes have the ordinary server icon)
    code = lab[lab.index("const labCmp = (a, b) =>"): lab.index("\nfunction labListInner")]
    driver = tmp_path / "order.js"
    driver.write_text(
        code + "\n"
        "const rows = [{id: 1, name: 'DE2'}, {id: 2, name: 'FI'}, {id: 3, name: 'rapido'}, {id: 4, name: 'DE1'}, {id: 5, name: 'CA'}, {id: 6, name: 'fi-test'}, {id: 7, name: 'BOT'}, {id: 8, name: 'FR'}, {id: 9, name: 'DE10'}, {id: 10, name: 'AT'}, {id: 11, name: 'at2'}, {id: 12, name: 'AZ'}];\n"
        "process.stdout.write(JSON.stringify(rows.slice().sort(labCmp).map(r => r.name)));\n",
        encoding="utf-8")
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    assert json.loads(r.stdout) == ["AT", "at2", "AZ", "BOT", "CA", "DE1", "DE2", "DE10", "FI", "fi-test", "FR", "rapido"]      # (the names in the alphabet - upper and lower case alike, DE10 after DE2 - and no country, no problem puts a row somewhere else)
    assert "const labLoc = " not in lab


def test_the_lab_row_is_the_owners_drawing_lamp_flag_name_provider_address_cpu_chart_traffic_and_two_buttons():
    """The owner, 2026-10-15: "make the design like this" (a lamp, the flag and the icon, the name with its PROVIDER under it - not the country, the address with a globe, the CPU number with a thin bar and RAM / Disk - the small CPU chart was taken out again, the traffic in two lines, the menu and a chevron)."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert lab.count('<i class="lab-lamp"') == 3 and "lab-lp" not in lab and "const labSub = s =>" in lab and "const pv = labProv(s);" in lab
    assert lab.count('<i class="lab-glb">${LAB_GLB}</i>') == 2 and "labSparkSvg" not in lab and "/api/profiles/spark" not in lab
    assert lab.count('<span class="tv"><b>') == 1 and ">Mb/s</small>" in lab      # (1.69.23: the used column is ONE total, the speed column ONE number - what the server gives out) and "const labGo = id =>" not in lab and "${labGo(" not in lab and "lab-go" not in lab
    assert ":is(td.lab-pb, td.lab-ip, td.lab-ld, td.lab-trf, td.lab-act)::before" in css and ".lab-ldx .lab-cpu b { order: -1;" in css and ".lab-spk" not in css and ".lab-go" not in css


def test_the_flag_fades_on_both_sides_there_is_no_check_button_and_add_server_is_the_kit_button():
    """The owner, 2026-10-15: "the flags fade on both sides", "remove Check", "the chevrons go", "Add server like the theme sheet: its theme, icon and style"."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert "labCheck()" not in lab and "window.labCheck = " not in lab and 'class="sm lab-chk"' not in lab and "window.labCheckOne = " in lab
    assert '<span class="lab-ic"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg></span><span class="lab-lb">Add server</span>' in lab and "＋</span><span class=\"lab-lb\">Add server" not in lab
    assert "td.name.has-flag::before { left: calc(var(--lab-start) - 30px); right: auto; width: 110px;" in css and "button.lab-add::before" in css and ".lab-bar .lab-chk" not in css


def test_the_bar_of_a_page_is_in_the_kits_look_primary_secondary_chip_segmented_and_field():
    """The owner, 2026-10-15: "these buttons and this row: this style" (the sheet of the UI kit)."""
    css = _web("lab.css")
    assert "width:" not in _web("uikit.css")                                           # (the kit file sets looks only, never a size)
    assert ".toolbar.joined :is(button.cta, button.pri) { border-radius: 11px !important; background-image: linear-gradient(180deg, #1a74ff 0%, #0a5cf2 100%)" in css and ".toolbar.joined .cta-ic::before" in css
    assert ".toolbar.joined .tcount {" in css and ".toolbar.joined .tabs button.on { background: #2d3f68" in css and ".tb-search input:focus { border-color: var(--uk-blue)" in css
    assert 'html[data-mode="light"] body #page .toolbar.joined .tabs {' in css


def test_the_panel_bar_is_in_the_kits_look_and_its_box_of_panels_is_fixed():
    """The owner, 2026-10-15: "remove the refresh here", "make the box fixed: many panels must not go out of the page", "like a MacBook" (= the UI kit sheet)."""
    css = _web("lab.css")
    assert ".pn-bar { height: 56px; box-sizing: border-box; overflow: hidden; }" in css and ".pn-bar .pn-seg { flex: 0 1 auto; min-width: 0; overflow-x: auto;" in css and "pn-chips" not in css
    assert ".pn-bar .pn-seg > button { flex: 0 0 auto; }" in css and "button.pn-add.ico" not in css
    js, pcss = _web("pg_usage.js"), _web("pg_usage.css")
    assert "window.pgUsagePop = btn =>" in js and "window.pgUsageRel = d =>" in js and "window.pgUsageAbs = () =>" in js and "pgUsageDates" not in js and 'class="pg-useg" role="group" aria-label="Range"' not in js
    assert ".pg-pop.open { opacity: 1; transform: none;" in pcss and ".pg-pop-ul {" in pcss and "prefers-reduced-motion" in pcss


def test_the_usage_overview_cards_are_two_rows_of_three_in_fixed_boxes():
    """The owner, 2026-10-15: "put them in two rows, fixed boxes, like a MacBook" (the UI kit sheet)."""
    css = _web("pg_usage.css")
    assert "html body #page .pg-rcs { grid-template-columns: repeat(3, minmax(0, 1fr)); grid-auto-rows: 220px;" in css and ".pg-rc { height: 100%; box-sizing: border-box;" in css and ".pg-rc-go { width: 28px; height: 28px; border-radius: 9px;" in css


def test_flags_keep_their_shape_tabs_keep_one_size_the_open_one_is_blue_and_windows_are_in_the_kits_look():
    """The owner, 2026-10-15: "the flags less stretched, fading more, grey and in colour when the row is pointed at", "tabs never change size, the chosen one a different colour", "the Add a server window like a MacBook"."""
    css = _web("lab.css")
    assert "td.name.has-flag::before { left: calc(var(--lab-start) - 30px); right: auto; width: 110px; background-size: cover;" in css and "opacity: .24 !important; filter: grayscale(1) !important;" in css and ".lab-tbl tr:hover td.name.has-flag::before { opacity: .4 !important; filter: none !important; }" in css
    assert ".tabs button { box-sizing: border-box; border: 1px solid transparent; font-weight: 600 !important; }" in css and ".tabs button.on { background: #2d3f68 !important;" in css
    assert "html body #modal :is(input:not([type=checkbox])" in css and "#modal input[type=number]::-webkit-inner-spin-button" in css and "html body #modal button.pri { border-radius: 11px !important;" in css and "#modal .modal-head > button { border-radius: 11px" in css
    assert "${dates}" not in _web("pg_usage.js") and "pg-usage-dates" not in _web("pg_usage.js")


def test_the_load_of_a_row_is_centred_and_its_bar_is_the_owners_flat_soft_blue():
    """The owner, 2026-10-15: "in the middle, the bar a little longer, the colour like the picture I sent" (a thick round bar, a soft blue on a slate track)."""
    css = _web("lab.css")
    assert ".lab-tbl th.lab-ld, html body #page .lab-tbl td.lab-ld { text-align: center; }" in css and ".lab-ldx .lab-cpu .bar { max-width: 170px; height: 9px; }" in css
    assert ".bar i { min-width: 8px; background: #66a3ff !important; box-shadow: none; }" in css and ".bar { background: #2a3350 !important; box-shadow: none; }" in css


def test_the_menus_use_flyouts_and_the_usage_range_button_lives_in_the_row_of_the_sections():
    """The owner, 2026-10-15: "as much as you can like Move to profile (flyouts), only the important actions on their own"; "bring the date to the lower row and make them alike"."""
    lab, js, css = _web("lab.js"), _web("pg_usage.js"), _web("pg_usage.css")
    assert lab.count("labSubItem(") >= 8 and 'labSubItem("Access", "key", access)' in lab and 'labSubItem("Tests", "gre", tests, {off, tip})' in lab and 'labSubItem("Install", "box", install, {off, tip})' in lab
    assert "monitor: '<path d=\"M6 20V11M12 20V4M18 20v-7\"/>'" in lab and "manage: '<path d=\"M4 7h10M18 7h2" in lab
    assert '<div class="pg-usec-row">' in js and "${back}<span class=\"pg-usec-r\">" in js and "${pgUsageRangeBtn()}</span></div>" in js and 'class="pg-useg pg-usec"' not in js and 'data-for="look"' in js and 'class="pg-lk${cur === "look"' in js and '["look", "Look up", true]' in js and 'class="pg-rng"' not in js.split("function pgUsageBarHtml() {", 1)[1].split("\n}", 1)[0]
    assert ".pg-usec-row .pg-rng { height: 36px; margin-left: auto;" in css and ".pg-usec-row .pg-back {" in css and ".pg-usec-row .pg-lk {" in css and ".pg-usec-r {" in css


def test_the_panel_tab_buttons_are_one_size_with_the_kits_radius_and_no_halo():
    """The owner, 2026-10-15: "the buttons differ in size in every tab: make them fixed and alike", "fix their rounded corners, like a MacBook"."""
    css, ucss = _web("lab.css"), _web("pg_usage.css")
    assert ".tabs { height: 36px; box-sizing: border-box; align-items: center; }" in ucss and ".tabs button { height: 28px !important; border-radius: 8px !important;" in ucss
    assert "0 0 0 3px rgba(47, 123, 255, .14)" not in css and ".tabs button.on { background: #2d3f68 !important; border-color: rgba(120, 170, 255, .5) !important; color: #fff !important; box-shadow: inset 0 0 0 1px rgba(120, 170, 255, .4) !important; }" in css


def test_no_word_over_the_lamp_no_refresh_in_usage_and_the_two_rows_of_the_panel_page_are_one_surface():
    """The owner, 2026-10-15: "remove the word Status so the names come closer", "remove the Refresh button", "make the two rows alike, like a MacBook"."""
    lab, css, js = _web("lab.js"), _web("lab.css"), _web("pg_usage.js")
    assert ">Status<" not in lab and "pgUsageRefresh" not in js and "↻ Refresh" not in js
    assert ".pn-top.pn-bar, #pn-body .pg-bar, #pn-body > .pn-bars > .toolbar) { background: #141a2b !important;" in css


def test_an_autofilled_field_keeps_the_kits_colours_and_the_doctor_buttons_are_one_segmented_look():
    """The owner, 2026-10-15: "the password field is yellow and the eye cannot be seen", "these buttons: size and style like a MacBook, alike"."""
    uk, css, app = _web("uikit.css"), _web("lab.css"), _web("app.js")
    assert "input:-webkit-autofill" in uk and "-webkit-text-fill-color: #e8ebf7 !important" in uk and "html body .eye { color: var(--uk-mut); }" in uk and "width:" not in uk
    assert ".ap-ttabs, .ana-head .tabs, .bt-range) { display: inline-flex;" in css and ".ap-ttabs .tab-ic {" in css and ".ap-ttabs .tic" not in css and ".ap-thead button:not([data-k]) { height: 32px; border-radius: 11px;" in css
    assert 'tabBtn("now", "wrench", "Active", nowN, "")' in app and 'tabBtn("ana", "bars", "Analytics", 0,' in app and '<i class="tic">' not in app.split("class=\"card ap-tasks fx-box\"", 1)[1].split("ap-tbody", 1)[0]          # (.tic is the round flag of a tunnel: it drew a ring around every icon; 1.57.33: the tabs after the owner's picture)


def test_the_geometry_of_a_lab_row_is_three_numbers_and_every_row_has_one_cell_per_column():
    """The owner, 2026-10-15: "the distance from the lamp exact and engineered, checked with a test": the lamp is inside the name cell, pad + dot + gap is where the icon starts, and the header, the colgroup and every kind of row agree on the number of columns."""
    import re

    lab, css = _web("lab.js"), _web("lab.css")
    pad, dot, gap = (int(re.search(rf"--lab-{k}: (\d+)px;", css).group(1)) for k in ("pad", "dot", "gap"))
    assert (pad, dot, gap) == (16, 14, 20) and "--lab-start: calc(var(--lab-pad) + var(--lab-dot) + var(--lab-gap));" in css
    assert "td.name, html body #page .lab-tbl th:first-child { padding-left: var(--lab-start); }" in css and "left: var(--lab-pad); top: 50%; width: var(--lab-dot); height: var(--lab-dot); margin: calc(var(--lab-dot) / -2) 0 0;" in css
    assert ".lab-tbl td.name .lab-nmw { margin-left: 0; }" in css and ".lab-tbl td.name .srv-ic { width: var(--lab-icon); height: var(--lab-icon); }" in css
    cols = re.findall(r'<col style="width:(\d+)%">', lab)
    heads = re.findall(r"<th[ >]", lab.split("<thead>", 1)[1].split("</thead>", 1)[0])
    server = lab.split("function labServerRow(p) {", 1)[1].split("const LAB_AD", 1)[0]
    node = lab.split("function labNodeRowHtml(p) {", 1)[1].split("const labGoneRow", 1)[0]
    gone = lab.split("const labGoneRow = ", 1)[1].split("const labRowOf", 1)[0]
    assert sum(map(int, cols)) == 100 and len(cols) == len(heads) == 7
    assert len(re.findall(r"<td[ >]|\$\{labCapCell\(", server)) == len(re.findall(r"<td[ >]|\$\{labCapCell\(", node)) == len(re.findall(r"<td[ >]", gone)) == 7      # (the Bandwidth cell of a server and of a node row is labCapCell)
    assert all(t.count('<i class="lab-lamp"') == 1 and t.index('<i class="lab-lamp"') < t.index('<div class="lab-nmw">') for t in (server, node, gone))     # the lamp is the first thing in the name cell


def test_the_lab_has_a_traffic_used_column_made_of_the_bytes_since_boot():
    """The owner, 2026-10-15: "put a traffic usage column here": the bytes the server's card carried since it started (a node: what its panel counted), value over unit, in the order Load | Traffic used | Bandwidth Mbit/s."""
    lab = _web("lab.js")
    assert '<th data-prio="3" title="Everything the network card has carried since the server started' in lab and ">Traffic used</th>" in lab
    assert lab.count('class="lab-trf lab-used"') == 2 and "labUsed(f.rx_bytes, f.tx_bytes)" in lab and "labUsed(I.d.downlink, I.d.uplink)" in lab and "const labUsed = (rx, tx) =>" in lab
    assert lab.index('class="lab-trf lab-used"') < lab.index('${labCapCell(s, on)}')      # (the used cell comes before the bandwidth cell, the line of the server)


def test_the_problems_of_a_server_are_tags_after_its_name_and_the_search_finds_them():
    """The owner, 2026-10-15: "when a server has a problem, put it as a tag in front of it: GRE x, Filtered ..." (the lamp ignores the way to the server, so the tags say it)."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert "const labIssueChips = s =>" in lab and "list.slice(0, 3)" in lab and '<td class="lab-pb">${labIssueChips(s)}</td>' in lab and "${labTagChip(p.tag, 1)}</b>" in lab and "...labIssues(s).map(i => i.txt)" in lab
    assert 'class="pill lab-iss ${i.act ? "act" : i.sev}"' in lab and "LAB_ISS_IC.bad" in lab and '"GRE ✕"' in lab and 'add("bad", "Filtered"' in lab
    assert ".lab-tbl td.lab-pb .lab-iss.bad { color: #ff8a9b;" in css and ".lab-iss.warn { color: #f5b94a;" in css and "height: 18px; margin: 2px 4px 2px 0; padding: 0 7px;" in css and "font-size: 10.5px;" in css


def test_every_helper_of_the_lab_rows_starts_its_own_line_so_no_comment_swallows_it():
    """A // comment glued in front of the next declaration silently removes it (the page then says "LAB_ISS_IC is not defined"): the helpers of the rows each begin a line."""
    import re

    lab = _web("lab.js")

    for name in ("LAB_AD", "LAB_GLB", "LAB_ISS_IC", "labUsed", "labIssueChips", "labTagChip", "labSub", "labLampTone", "labBusyHtml", "labPgSrv", "labGoneRow", "labRowOf"):
        assert re.search(rf"^(const|function) {name}\b", lab, re.MULTILINE), name


def test_a_node_row_has_no_version_line():
    """The owner, 2026-10-15: "remove the node version altogether: one of them has it, two do not"."""
    import re

    lab = _web("lab.js")
    node = lab.split("function labNodeRowHtml(p) {", 1)[1].split("const labGoneRow", 1)[0]
    assert "ver" not in re.findall(r"\b(ver)\b", node) and "d.version" not in node and "<small>" not in node.split('class="lab-nm"', 1)[1].split("</div>", 1)[0]


def test_the_traffic_arrows_have_the_colour_of_the_small_text_under_the_load():
    """The owner, 2026-10-15: "only the colour of the arrows like the colour of this text (RAM 35 % · Disk 33 %)"."""
    css = _web("lab.css")
    assert ".lab-tbl .lab-trf .ta.d, html body #page .lab-tbl .lab-trf .ta.u { color: var(--mut); }" in css and ".lab-ldw small { color: var(--mut);" in css


def test_the_lab_list_is_a_box_of_one_fixed_height():
    """The owner, 2026-10-15: "the box of this part fixed too": the generic box fitter gives the Lab list a height, not only a maximum height."""
    app = _web("app.js")
    assert 'const fixed = !!pg.querySelector(".cf-top, .lab-root");' in app and "if (fixed) { b.style.height = mh + " in app


def test_the_segment_buttons_and_icon_buttons_of_the_panel_bar_fit_inside_their_track():
    """The owner, 2026-10-15: "fix the boxes here too" - measured in a real browser the 32 px buttons stuck out of the 36 px track: 28 px now."""
    css = _web("lab.css")
    assert ".pn-bar .pn-ksw .pn-seg { height: 36px; box-sizing: border-box; align-items: center; }" in css and ".pn-bar .pn-ksw .pn-seg > button { height: 28px; min-height: 0;" in css and ".pn-ksw .lab-tabact .lab-ib { width: 28px; height: 28px; min-height: 0; }" in css


def test_the_banner_of_a_server_window_is_one_slim_row():
    """The owner, 2026-10-15: "instead of this big box a more compact thing in one row": icon, title, what is wrong and the buttons in one line."""
    lab, css = _web("lab.js"), _web("lab.css")
    banner = lab.split("function labBanner(s) {", 1)[1].split("/* -----", 1)[0]
    assert 'class="lb-m ${i.lvl === "bad" ? "err" : ""}" title="${esc(i.text)}"' in banner and banner.count('<div class="lb-t">') == 4
    assert ".lab-ban { align-items: center; gap: 10px; min-height: 42px;" in css and ".lab-ban .lb-t > .lb-m { min-width: 0; overflow: hidden; text-overflow: ellipsis;" in css


def test_the_lookup_card_has_the_kits_look_and_an_icon_button_instead_of_show_usage():
    """The owner, 2026-10-15: "make this like a MacBook and put ... in place of its button" (read as: the text button becomes an icon button)."""
    js, css = _web("pg_usage.js"), _web("pg_usage.css")
    form = js.split("function pgUsageLookFormHtml() {", 1)[1].split("\n}", 1)[0]
    assert 'class="pg-ibtn"' in form and "Show usage</button>" not in form and 'aria-label="Show usage"' in form and "pgUsageIcon.search" in form
    assert ".pg-usage-look .pg-ibtn { flex: none; width: 36px; height: 36px;" in css and ".pg-usage-look .pg-usage-row input { flex: 1 1 auto;" in css and ".pg-usage-look .pg-useg { height: 36px;" in css


def test_the_kebab_dots_are_vertical_and_the_heard_over_ssh_strip_is_blue():
    """The owner, 2026-10-15: "make these dots vertical", "the green bar changes to this colour" (a bright blue, the quiet cells a slate blue)."""
    lab, css = _web("lab.js"), _web("lab.css")
    assert '<circle cx="12" cy="5" r="1.9"/><circle cx="12" cy="12" r="1.9"/><circle cx="12" cy="19" r="1.9"/>' in lab and 'cx="5" cy="12"' not in lab.split("const LAB_DOTS = ", 1)[1].split("\n", 1)[0]
    assert ".lab-ups-row .c2 { background: #4d87f2; }" in css and ".lab-ups-row .cn { background: #2b3858; }" in css and ".lab-strip .c2 { background: #4d87f2; }" in css and "var(--ok); opacity: .75" not in css


def test_the_traffic_columns_have_smaller_type_and_arrows():
    """The owner, 2026-10-15: "make the fonts and the arrows smaller"."""
    css = _web("lab.css")
    assert ".lab-trf .tv b { font-size: 13px; }" in css and ".lab-tbl .lab-trf .ta { width: 14px; height: 14px; }" in css and ".lab-tbl .lab-trf .ta svg { width: 14px; height: 14px; stroke-width: 2; }" in css


def test_the_user_template_is_the_last_section_of_settings_and_the_gauges_are_soft_blue():
    """The owner, 2026-10-15: "remove the Templates tab and add only the user template inside Settings", "the green bars inside: blue like the bars I sent"."""
    app, admin, access, ucss = _web("app.js"), _web("pg_admin.js"), _web("pg_access.js"), _web("pg_usage.css")
    assert '.filter(([t]) => mine.includes(t) && t !== "templates")' in app and '(t === "settings" && pn.tab === "templates")' in app
    assert '["utpl", "User template", false, "", "pnTab(\'templates\')"]' in admin and "window.pgSetSeg = () =>" in admin and 'if (pn.tab !== "settings") { pnTab("settings"); return; }' in admin and "if (S.S.sections[i]) b.classList.toggle" in admin
    assert "render: (id, box) => pgAccessTemplates(id, box)}" in access and "pgCtplView" not in access and "pgSetSeg" in access
    assert ".pg-leg i).cool { --pc: #8db4ff; }" in ucss and 'cls: v > bad ? "bad" : v > warn ? "warn" : "cool"' in _web("pg_usage.js")


def test_the_load_of_a_row_is_smaller():
    """The owner, 2026-10-15: "make these smaller" (the number, the bar and the line under it)."""
    css = _web("lab.css")
    assert ".lab-ldx .lab-cpu b { font-size: 12px; }" in css and ".lab-ldx .lab-cpu .bar { max-width: 120px; height: 6px; }" in css and ".lab-ldw small { font-size: 10px; }" in css


def test_there_is_no_system_tab_and_its_users_box_is_in_usage_users():
    """The owner, 2026-10-15: "remove the System section and move that Users box to Usage > Users"."""
    app, js = _web("app.js"), _web("pg_usage.js")
    assert 'settings: ["usage", "settings", "templates"]};' in app and '"system"' not in app.split("const PG_SUBS = ", 1)[1].split("\n", 1)[0].split("//", 1)[0]
    assert "function pgUsageUsersBoxHtml(ov) {" in js and '<div data-for="users"><div id="pg-usage-ubox"></div>' in js and 'pgUsagePut("#pg-usage-ubox", s.ov ? pgUsageUsersBoxHtml(s.ov) : "");' in js


def test_autofill_stays_dark_inside_windows_and_the_panel_mode_switch_shows_the_chosen_one():
    """The owner, 2026-10-15: the Address field of the panel window was yellow with light text; "API key / token | Sign in once" showed no chosen one."""
    uk, css = _web("uikit.css"), _web("lab.css")
    assert "html body #modal input:-webkit-autofill:focus { -webkit-box-shadow: 0 0 0 1000px #0f1424 inset, 0 0 0 3px rgba(59, 130, 246, .30) !important;" in uk and "transition: background-color 9999s ease-out 0s !important; }" in uk and "width:" not in uk
    assert 'html[data-mode="light"] body #modal input:-webkit-autofill, ' in uk and "-webkit-text-fill-color: #14213d !important;" in uk
    assert "html body #modal .tabs.pn-mode button.on { background: #2d3f68 !important;" in css and "html body #modal .tabs.pn-mode { display: inline-flex;" in css


def test_the_add_form_has_a_drawer_per_protocol_a_core_field_and_the_user_template_tick():
    """The owner, 2026-10-15: "arrange the make-a-config part, the suggested configs in order, VLESS in a drawer, the core can be chosen from there" - and, a little later, "bring the user template back"."""
    js, css = _web("pg_kinds.js"), _web("pg_kinds.css")
    assert '<details class="pg-kind-dr" name="pg-kind-acc" data-p="${esc(f.id)}"' in js and 'class="pg-dr-sel"' not in js and "if (own) d.open = true;" in js and "const pgKindShort = k =>" in js      # (a drawer per family: 1.58.0 - the four protocols and the ones the owner added)
    assert 'name="template" checked' in js and "pgKindTplSync();" in js and "b.template = f.elements.template.checked;" in js and ".pg-kind-tpl .chk" in css
    form = js.split("function pgKindFormHtml(inline) {", 1)[1].split("</form>", 1)[0]
    assert form.count('name="core_id"') == 1 and form.index('name="core_id"') < form.index('<details class="pg-kind-adv">') and form.index('name="address"') < form.index('name="core_id"') < form.index('name="port"')
    assert ".pg-kind-dr > summary {" in css and ".pg-kind-dr[open] > summary::after" in css and ".pg-kind-quick { grid-template-columns: 1.1fr 1.2fr 1.2fr .8fr 1.1fr 1.7fr; }" in css


def test_settings_is_one_fixed_card_with_the_kits_segmented_sections_and_36_px_controls():
    """The owner, 2026-10-15: "redesign Settings like the other sections: neat and compact"."""
    js, css = _web("pg_admin.js"), _web("pg_admin.css")
    paint = js.split("function pgAdminPaintSettings(box) {", 1)[1].split("\nfunction pgAdminDraw", 1)[0]
    assert paint.rstrip().endswith("}") and "foot) */" in paint                              # (the function is closed on its own line: a // comment had swallowed the brace and only node --check noticed)
    assert '<div class="card pg-admin-card fx-box">' in paint and 'class="pg-admin-ib"' in paint and "One section is saved at a time." not in paint and "if (typeof fxFit === \"function\") fxFit();" in paint
    assert paint.index('class="pg-admin-sechead"') < paint.index('class="pg-admin-formbox"') < paint.index('class="pg-admin-foot"')
    assert ".pg-admin-seg { flex-wrap: nowrap; align-items: center; gap: 2px; height: 36px;" in css and ".pg-admin-seg button.on { background: #2d3f68;" in css and ".pg-admin-card .pg-admin-sw { height: 36px;" in css and "minmax(280px, 1fr)); gap: 14px 18px; align-items: end;" in css and ".pg-bar .pg-admin-ib { width: 36px; height: 36px; }" in css


def test_the_boxes_of_usage_users_are_alike_and_fixed():
    """The owner, 2026-10-15: "make the boxes of this part alike and fixed"."""
    css = _web("pg_usage.css")
    assert ".pg-ub { height: 128px; overflow: hidden; margin: 0 0 10px; }" in css and ".pg-usage-two { grid-auto-rows: 380px; }" in css
    assert '.pg-usage [data-for="users"] .pg-usage-card, html body #page .pg-ub { border-radius: 16px;' in css and ".pg-usage-two > div > .pg-usage-card { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; overflow: hidden; }" in css
    assert ".pg-usage-two .pg-usage-row select, html body #page .pg-usage-two .pg-usage-row input { height: 36px;" in css


def test_the_empty_panel_page_is_one_fixed_card():
    """The owner, 2026-10-15: "make a fixed box for this part too" (the Panel page with no panel yet)."""
    app, css = _web("app.js"), _web("lab.css")
    assert "const pnFirstCard = () => `<div class=\"card pn-first fx-box\">" in app and "pnBar([], \"\", \"\") + pnFirstCard()" in app and "<span class=\"pn-none mut\">No panel yet</span>" in app
    assert "its usage, its system" not in app and ".pn-first { display: flex; flex-direction: column; align-items: center; justify-content: center;" in css


def test_the_panel_page_helpers_each_start_their_own_line():
    """A // comment glued in front of the next declaration swallowed `const pnBar` once (the page then failed to load): the helpers of the Panel bar each begin a line."""
    import re

    app = _web("app.js")

    for name in ("pnFirstCard", "pnEmptyPage", "pnBar", "pnTabBtns", "pnTabs"):
        assert re.search(rf"^(const|function) {name}\b", app, re.MULTILINE), name


def test_the_kit_switch_the_fixed_activity_box_and_the_save_row_of_the_user_window():
    """The owner, 2026-10-15: "fix that button" (the switch of the picture), "a fixed box for Activity", "put Save and Cancel right", "the default is PasarGuard"."""
    css, users, app = _web("lab.css"), _web("pg_users.js"), _web("app.js")
    assert "label.ob2-sw i { display: block; position: relative; width: 40px; height: 24px;" in css and "label.ob2-sw:has(input:checked) i::after { transform: translateX(16px); }" in css and "linear-gradient(180deg, #2f9dff, #0a6cf0)" in css
    assert "#modal .pgu #pgu-actbody { height: 150px; max-height: none; overflow: auto; }" in css and "#modal .ue .pu-save { position: sticky; bottom: 0;" in css and "justify-content: flex-end;" in css
    assert 'onclick="closeModal()">Cancel</button><button class="pri" type="submit">Save</button></div></form>`, "wide ue pgu"' in users
    assert '<select name="type" onchange="pnHint(this.form)"><option value="pasarguard">PasarGuard</option><option value="marzban">Marzban</option></select>' in app


def test_the_roles_window_is_compact_and_the_admin_rows_have_a_face():
    """The owner, 2026-10-16: "an emoji instead of the green lines", "compact these too, fix their buttons"."""
    css, adm = _web("lab.css"), _web("pg_admin.js")
    assert 'const pgAdminEmo = base => base || "🧑‍💼"' in adm and '<i class="pg-admin-emo"' in adm and adm.count("pgAdminEmo(") >= 2 and "\nfunction pgAdminRow(a) {" in adm
    assert "#page .pg-admin-box .tbl tbody tr td:first-child { border-left: 0 !important; box-shadow: none !important; }" in css and ".pg-admin-nm .pg-admin-emo {" in css
    assert "#modal .pg-admin-form2 .frm-act { position: sticky; bottom: 0;" in css and "flex-direction: row-reverse;" in css and "#modal .pg-admin-permwrap { max-height: none; overflow: visible;" in css and "#modal .pg-admin-win .modal-body { overflow-x: hidden; }" in css
    assert "#modal .pg-roles-form .pg-roles-lim .kf > span:first-child { min-width: 0;" in css and "#modal .modal-head button > .bt { margin-left: 6px; }" in css


def test_every_admin_has_the_same_emoji():
    """The owner, 2026-10-16: "one admin emoji, the same for all"."""
    adm = _web("pg_admin.js")
    assert adm.count("${pgAdminEmo()}") == 1 and 'pgAdminEmo("🔑")' in adm and "owner ? " not in adm.split("const pgAdminEmo")[1].split("\n")[0]


def test_the_doctor_page_after_the_picture_and_the_tab_switch_that_does_not_jump():
    """The owner, 2026-10-16: the Tunnel Doctor after his design picture (three mode cards, Active Tasks / Completed / Auto Moves / Analytics, How it works, All nodes),
    a switch between CDN / Tunnel manager / Tunnel Doctor that does not jump (one bar shape, one width, no late paint of the old tab), Create tunnel without a redraw, the kit menu of its selects, the why line of a failed build."""
    app, lab, css, dr, index, main = _web("app.js"), _web("lab.js"), _web("lab.css"), _web("doctor.css"), INDEX, (WEB.parent / "main.py").read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/static/doctor.css">' in index and '"doctor.css"' in main
    assert 'seg("off", "Off", "Only monitors and reports.' in app and 'seg("fix", "Fix", "Restarts, rebuilds' in app and 'seg("move", "Fix + move"' in app and "mcard(" not in app and "window.apHow" not in app and "apNodePick" not in app and "dr-node" not in app and 'window.apStep = (btn, dir) =>' in app      # (2026-11-04: the three mode cards are ONE segmented bar)
    assert "`<div class=\"dr-top dx-top\">${storm}${disturb}${warpBox}${l2Box}${modes}</div>" in app and ".dr-head, .dr-top, .set-top" in app and 'if (pg0 && pg0.querySelector(".fx-box")) fxFit();' in app
    assert 'const warpBox = dc && (dc.warp || []).length ?' in app and 'const warpRow = w =>' in app and 'class="dx-iss warp ${w.state}"' in app and "html body #page .dx-iss.warp { flex-wrap: wrap; }" in dr      # (1.69.239: a line for every AI config the WARP watch works on, above the mode bar)
    assert "navCtl.abort(); navCtl = new AbortController(); navSeq++; state.resetScroll = true; const m = $(\".main\"); if (m) m.scrollTop = 0; staleGuard(); }\n  subSet(page, k); refresh();" in app
    assert "html body .main { scrollbar-gutter: stable; }" in css and "html body.tabbed #page > .dr-top:first-child { border-top-left-radius: 0; margin-top: 0; }" in dr and "html body #page .dx-seg button.on {" in dr and "html body #page .dx-empty {" in dr
    assert "const apModeDraw = (box, k) =>" in app and 'const bd = $("#ap-t-" + k); if (bd) bd.scrollTop = 0; fxFit();' in app and "html body #page .ap-tasks.fx-box { flex: none; overflow: hidden; }" in dr
    assert "window.openBuild = async () => {" in app and 'if (state.page === "tunnels" && $("#page .tun-box")) { state.build = true;' in app
    assert "function nkDdOpen(sel, anchor) {" in app and 'select[data-dd]' in app and '<select name="ttype" data-dd data-ddw="520"' in app and '<select name="iran_id" required data-dd' in app and "html body .nk-dd .nk-dd-i.on .nk-dd-ck { visibility: visible; }" in css and "function nkDdIc(name, title, g) {" in app and "html body .nk-dd .nk-dd-ic {" in css
    assert "const apWhy = s => {" in app and 'apWhyHtml(s)' in app and "html body .fx-line .fx-why {" in css
    assert 'a.classList.toggle("nav-nopanel", dim)' in lab and "window.labNoPanel = () =>" in lab and "html body nav a.nav-nopanel { opacity: .38;" in css and 'const nop = k => k !== "settings" && state.page === "pgpanel" && window.labNoPanel && labNoPanel();' in app


def test_about_and_update_after_the_picture_four_fixed_boxes_and_the_security_button():
    """The owner, 2026-10-16: "build these, all the boxes fixed" (the picture of About & update) and "a button Sign out of other devices under the password boxes"."""
    app, upd, css = _web("app.js"), _web("pg_update.js"), _web("lab.css")
    assert '`<div class="abt-wrap"><div class="abt-grid${LICENSE_UI ? "" : " abt-nolic"}">`' in app and 'id="about-hero"' in app and 'id="about-pill"' in app and 'id="lic-head"' in app and 'id="eng-box"' in app and "${!LITE && window.pgUpdBody ? pgUpdBody() : \"\"}</div>`" in app and '<div class="abt-foot"' in app and 'id="abt-env"' not in app and '"Works by", "API based"' in app and "Parallel SSH" not in app
    assert 'pgupd: ["🧩 PasarGuard"' not in app and "pgUpdCard" not in app and 'if (state.stab === "update") { aboutLoad(); enginesLoad(); if (LICENSE_UI) licLoad(); if (window.pgUpdLoad) pgUpdLoad(); }' in app and "pgupd: SI.box" not in app
    assert 'window.pgUpdBody = () => `<div class="abt-card abt-pg">' in upd and "window.pgUpdCard" not in upd and 'id="pgu-pill"' in upd and 'id="pgu-box"' in upd
    assert "grid-template-rows: 156px 316px;" in css and "html body #page .abt-foot {" in css and 'html body #page .sf[data-name="About & update"] > h3 { display: none; }' in css and "html body #page .tcr-list {" in css
    assert 'void m.offsetWidth; m.classList.add("open");' in app and 'const hd = $("#lic-head"); if (hd) hd.innerHTML = head;' in app
    assert 'onclick="pwOutToggle(this)"' in app and 'window.pwOutToggle = b =>' in app and 'name="logout_others"' not in app and 'logout_others: out' in app and "html body #page .pwf-btns {" in css and 'class="pwf-out on" aria-pressed="true"' in app and "html body #page .pwf-btns .pwf-out {" in css and '<small>at least 10 characters</small></div><div class="pwf-f">' in app and "html body #page .si.pw .pwf-f .pwi, html body #page .si.pw .pwf-f .pwi .si-f { width: 100%;" in css and "html body #page .si.pw { grid-template-columns: 38px minmax(0, 1fr); }" in css and "html body #page .abt-foot { flex: none; display: flex; flex-wrap: nowrap; justify-content: space-between;" in css and "html[data-fluid] body #page .si.pw { grid-template-columns: 38px minmax(0, 1fr); }" in _web("fluid.css") and "html body #page .si.pw .si-b { padding-right: 46px; }" in css


def test_one_draw_at_a_time_the_bar_with_its_page_and_no_spinner_between_panel_tabs():
    """The whole-panel smoothness review, 2026-10-16: one draw at a time per page and tab; the bar of tabs shows together with its page; the Panel keeps the tab that was open, dimmed, until the new one has its data;
    a late answer never paints the users of the panel that was left; one poll per action; the engines box follows a check with a flag that dies with the box."""
    app, com, css = _web("app.js"), _web("pg_common.js"), _web("lab.css")
    assert "if (refresh.p && refresh.seq === navSeq) { refresh.again = true; if (quiet !== true) refresh.quiet = false; return refresh.p; }" in app and "async function refreshNow() {" in app and app.count("async function refresh(quiet) {") == 1      # (1.69.76: refresh(true) is a round nobody asked for - drawn in place)
    assert '$("#subnav").classList.toggle("hidden", !subBarOn(state.page));      // the bar of tabs shows (or goes) together with the page' in app and '$("#subnav").classList.toggle("hidden", !subBarOn(page));' not in app and 'box.classList.toggle("hidden", !subBarOn(state.page));' not in app
    assert '<div id="pn-body" data-own class="${keep && changed ? "pn-busy" : ""}">' in app and 'c.querySelectorAll(":scope > .pn-bars").forEach(x => x.remove()); return c.innerHTML;' in app
    assert 'if (!box.isConnected || String(pn.id) !== String(id) || pn.tab !== "users") return;' in app and "const FOLLOWING = new Map();" in app and "if (FOLLOWING.has(aid)) { const f = FOLLOWING.get(aid); f.box = box; return f.p; }" in app
    assert "if (d.checking) { if (!box._follow) { box._follow = true; engineFollow(); } }" in app and 'finally { const b = $("#eng-box"); if (b) b._follow = false; }' in app
    assert "if (box.dataset.tab === pn.tab) return;" in com and "box._lt = setTimeout(() => { if (box.isConnected && box.classList.contains(\"pn-busy\")) pgSpin(box, text); }, 350);" in com and 'box.classList.remove("pn-busy"); box.dataset.tab = pn.tab;' in com
    assert "html body #page #pn-body.pn-busy > :not(.pn-bars) { opacity: .45; pointer-events: none;" in css


def test_the_shop_bot_is_seen_nowhere_in_the_menu_and_the_backup_password_is_a_switch():
    """The owner, 2026-10-16: everything of the Shop bot is off and seen nowhere in the menu; the backup password is a switch under the backup list; the schedule is one compact row."""
    app, css = _web("app.js"), _web("lab.css")
    assert 'const SET_OFF = new Set(["bot"]);' in app and "settings: Object.entries(SET_TABS).filter(([k]) => !SET_OFF.has(k)).map(([k, v]) => [k, navPlain(v[0]), TAB_SVG[k] || SI.gear])};" in app
    assert 'const cur = SET_TABS[state.stab] && !SET_OFF.has(state.stab) ? state.stab : "account";' in app and 'function tabSet(k) { if (SET_OFF.has(k)) return;' in app and "Object.entries(SET_TABS).filter(([k]) => !SET_OFF.has(k)).map(([k, v]) => `<button class=\"${k === cur ? \"on\" : \"\"}\" onclick=\"setTab('${k}')\">" in app
    assert 'Object.entries(bk.parts).filter(([k]) => k === "panel").map(part).join("")' in app and "the shop bot: kept here" not in app          # (1.69.248: the L2TP part has its own window on the L2TP tab, so the card shows the panel's row only)
    assert 'const passRow = `<div class="bk1-r bk1-k' in app and "pgSw(!!bk.has_passphrase, \"bkPassToggle(this)\"" in app and "window.bkPassToggle = el =>" in app and 'id="bpw-form"' in app
    assert '<form class="bk1-sc bk-sched" onsubmit="return saveBackup(event)">' in app and 'name="enabled" title="Automatic backups"' in app and "html body #page .bk1 { border: 1px solid var(--uk-line); border-radius: 18px;" in css and "html body #page .bk1 .bk1-r { display: grid;" in css          # (1.59.0) the owner: "make it a box and one piece, unified, MacBook style": ONE box, a row each for the panel, the password and the schedule, a hairline between them
    assert '`<div class="bk1">${Object.entries(bk.parts).filter(([k]) => k === "panel").map(part).join("")}${l2Bk}${gdBk}${passRow}${sched}</div>`' in app and 'class="sl bpw"' not in app
    assert "<b>L2TP accounts</b>" in app and "go('l2tp'); setTimeout(() => l2BkOpen(), 400)" in app          # (1.69.251, the owner: "I did not find the L2TP backup in the panel" - he looked on this card: a row says where it lives and opens it)


def test_the_api_tab_of_settings_gathers_every_api_connection():
    """The owner, 2026-10-16: "make this section API and bring every API connection here": the tab AI became API - this panel's tokens (moved out of Security) and docs,
    the state of the AI key, the Telegram bot, the probe, the DNS accounts and the panels, each with the way to its place; the AI assistant card stays under it."""
    app = _web("app.js")
    assert 'ai: ["🔌 Api & Key",' in app and '["Api & Key"]],' in app and "ai: SI.link," in app
    assert 'sFrame("Api & Key", LITE ? "This panel' in app and "async function apiLoad() {" in app and 'window.apiGo = n =>' not in app and 'const tokBox = abBox({icon: SI.key, title: "API tokens"' in app and 'const instBox = abBox({icon: SI.down, title: "Install a probe"' in app and '<div class="ab-list">${apiBox}${tokBox}${aiBox}${tgBox}${!LITE && window.baleBoxHtml ? baleBoxHtml() : ""}${probeBox}${instBox}${dnsBox}${LITE ? "" : panelsBox}</div>' in app and "const abBox = o =>" in app
    assert '  const s = await api("/api/auth/security");' in app and '${gR}${gP}</div>${gW}`;' in app and '"narrow");\n    apiLoad();' in app and 'toast("Token revoked", "ok"); apiLoad();' in app
    assert 'const aiBody = sCat(' not in app and 'title: "Use"' not in app and '${backups}${apiFrame}${shop}' in app and 'window.aiSave = async (e, pid) =>' in app and 'window.saveAi' not in app and 'f.enabled.checked' not in app and 'onsubmit="return aiSave(event, \'${c.id}\')"' in app and 'id="${f.id}"' in app
    assert 'title: "Telegram bot", pill: tg.has_token' in app and 'form: {id: "tg-form", submit: "saveTelegram(event)"}' in app and 'alerts: ["🔔 Alerts"' not in app and 'const tgOn = !!(tg.enabled && tg.has_token && tg.chat_id);' in app and 'window.alertsWin = async kind =>' in app and "alertsWin('rules')" in app and "alertsWin('report')" in app and "alertsWin('windows')" in app and 'async function setData() {' in app and '${security}${backups}' in app
    assert "Manage in" not in app and 'const dnsBox = abBox({icon: SI.cloud, title: "DNS accounts"' in app and 'const panelsBox = abBox({icon: SI.cube, title: "Marzban / PasarGuard panels"' in app and 'const probeBox = abBox({icon: SI.probe, title: "Probe"' in app and 'form="probe-form"' in app and 'const aiBody' not in app and 'const probeBody' not in app and 'html body #page .ab-list {' in _web("lab.css") and 'html body #page .ab {' in _web("lab.css")
    assert "window.apiPanelEdit = id =>" in app and 'onclick="dnsAccForm()">${ib(SI.plus, "Add account")}' in app and 'onclick="pnAddWin()">${ib(SI.plus, "Add panel")}' in app and 'probe: ["🛰 Probe"' not in app and 'const probe = sFrame' not in app and "html body #page .sf .ss .sr.li" not in _web("lab.css") and "Open Settings → Api & Key" in app


def test_more_smoothness_the_tab_style_with_the_page_the_bar_in_place_and_quiet_timers():
    """The whole-panel smoothness review, 2026-10-16 (second batch)."""
    app = _web("app.js")
    assert 'const TABBED = new Set(["tunnels", "pgpanel", "configs"]);' in app and 'if (TABBED.has(page)) document.body.classList.add("tabbed");' in app
    assert "morphHtml(box, `<div class=\"tabs sub-tabs\">${list.map(" in app and "if (b.matches(\".fx-box\")) return; const mh = Math.max(150" in app
    assert "if (pnPS() !== pn.curPS) pnUsersLoad(+pn.id); else pnFitSoon(pn.curPS);" in app and '.nk-dd, .lab-menu, .pn-uchk:checked, .pn-hchk:checked' in app


def test_the_rows_of_active_are_one_line_and_the_log_opens_under_the_row_that_is_clicked():
    """The owner, 2026-10-16 (his picture): a dot, buttons - blue for what to do; 2026-11-04 (his picture of the page): "very short information, easy to work with, no extra explanations - and the log when I click on it":
    ONE line per tunnel (dot, name, the reason in a few words, what the Doctor does), the facts, the log and the buttons under the row; the open row survives the redraw."""
    app, dr = _web("app.js"), _web("doctor.css")
    page = app.split("PAGES.actions = async", 1)[1].split("window.apRow =", 1)[0]
    assert '<div class="dx-row" role="button"' in page and 'onclick="apRow(this, ' in page and '<i class="dx-dot ${dotOf(t, kind)}"></i>' in page and 'class="dx-story fix"' in page
    assert '${apIc("sync")}<span>Move now</span>' in app and "📡" not in page and ">Detail<" not in page and "apLive(" not in page and "work-chip" not in page          # (no "Detail" link, no "Live" button, no "watching" chip: the click opens the log)
    assert "const dotOf = (t, kind) =>" in page and '"red" : "amber"' in page and "const reasonOf = (t, kind) =>" in page
    assert "window.apRow = (el, name) =>" in app and "const apLogFill = async name =>" in app and "state.apOpen === t.name" in page and "if (state.apOpen) apLogFill(state.apOpen);" in page          # (the open row is drawn open and its log is read again: it is live while the Doctor works)
    for sel in (".dx-row {", ".dx-item.open > .dx-log { display: block; }", ".dx-dot.red {", ".dx-why {", ".dx-seg button.on {"):
        assert "html body #page " + sel in dr, sel
    assert "html body #page .ap-tasks .nw-box.sug-box {" in dr


def test_the_model_of_the_ai_is_a_field_with_a_list_that_opens_as_the_kit_menu():
    """The owner, 2026-10-16: any model the user wants can be added; the list drops down."""
    app, css = _web("app.js"), _web("lab.css")
    assert 'const AI_MODELS = [["claude-fable-5-1", "Fable 5.1' in app and "window.nkCombo = async btn =>" in app and '<span class="nk-combo" data-pid="${c.id}"><input name="model"' in app and 'onmousedown="event.preventDefault(); nkCombo(this)"' in app
    assert "function nkDdOpen(sel, anchor) {" in app and "if (s.__combo) { s.__combo.value = s.options[i].value;" in app and "aiRemember(pid, f.model.value);" in app and "html body #page .sf .nk-combo .nk-combo-b {" in css


def test_the_add_account_type_form_in_two_columns_with_pictures():
    """The owner, 2026-10-16 (his picture): the drawers on the left, one card with the note and the fields in pairs on the right; one drawer open at a time."""
    js, css = _web("pg_kinds.js"), _web("pg_kinds.css")
    assert '<div class="pg-kind-cols"><div class="pg-kind-groups">${chips}</div><div class="pg-kind-side">' in js and '</div></div>${inline ? subs : ""}</div>${inline ? "</div>" : ""}`;\n}' in js and "const PKI = {};" in js and "const pgKindIc = k =>" in js
    assert '<i class="pg-dr-i" aria-hidden="true">${pgKindFamIcon(f)}</i>' in js and '<span class="pg-kf"><i class="pg-kf-i">${PKI.user}</i>' in js and 'name="core_id" data-dd' in js and 'name="group" data-dd' in js and '${PKI.spark}<span>Make it…</span>${PKI.chev}' in js
    assert 'document.addEventListener("toggle", e => {' in js and ".pg-kind-dr[open]" in js
    assert "html body #page .pg-kind-cols { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.05fr);" in css and "html body #page .pg-kind-side .pg-kind-quick { grid-template-columns: repeat(2, minmax(0, 1fr));" in css


def test_create_tunnel_waits_for_the_second_server():
    """The owner, 2026-10-16: with no server added the button is disabled; when the second server is added it becomes active."""
    app, css = _web("app.js"), _web("lab.css")
    assert "const nSrv = (srvAll || state.serversCache || []).length;" in app and '${nSrv >= 2 ? "" : "disabled"}' in app and "add an Iran server and a foreign server first (Servers)" in app
    assert "if (Array.isArray(state.serversCache) && state.serversCache.length < 2) { toast(" in app and "html body #page .toolbar.joined button.cta:disabled {" in css


def test_add_tab_is_one_frame_with_the_subscription_configs():
    """The owner, 2026-10-16: the Add sections in one frame of one size whichever drawer is open, and the empty right side shows the subscription configs (the hosts)."""
    js, css = _web("pg_kinds.js"), _web("pg_kinds.css")
    assert "inline ? '<div class=\"pg-kind-frame\">' : \"\"" in js and 'id="pg-kind-subs"' in js and "Subscription configs" in js
    assert "window.pgKindSubs = async () =>" in js and "pgKindPick(\"vless-reality\"); pgKindSubs();" in js and "/hosts`)).hosts" in js
    assert ".pg-kind-frame .pg-kind-cols { grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr) minmax(0, 1fr);" in css and "height: clamp(500px, calc(100vh - 260px), 640px)" in css
    assert ".pg-kind-frame .pg-kind-subs { overflow: hidden; }" in css and ".pg-ks-list { flex: 1 1 auto; overflow-y: auto;" in css


def test_security_is_one_column_again_like_the_owners_picture():
    """The owner, 2026-10-16 (his picture): Settings -> Security is one column, the boxes one under the other; Sign out of other devices is a button beside Change password; no two-column grid, no switch."""
    app, css = _web("app.js"), _web("lab.css")
    assert 'box.innerHTML = `${codes}${hero}${setup}<div class="sl">${sec.setup ? "" : g2}${gR}${gP}</div>${gW}`;' in app and "sec-cols" not in app and "sec-cols" not in css
    assert '<button type="button" class="pwf-out on" aria-pressed="true" onclick="pwOutToggle(this)"' in app and "pwf-sw" not in app and "pwf-sw" not in css and 'logout_others: out' in app and "html body #page .pwf-btns .pwf-out.on {" in css
    assert "chev: true" not in app.split("const gP = sItem(")[0].split("const g2 = sItem(")[1] and "const gR = sItem({ok: onR," in app and "const gP = sItem({ok: onP," in app      # (the three arrows of Security are gone, the owner, 2026-10-16)
    assert '${on2 ? "checked" : ""}' in app and '${on2 ? "secOff()" : "secSetup()"}' in app      # (the Two-step switch works: it shows the real state and starts the turn-on / turn-off)
    assert 'gprompt("Your password, to confirm:", "", {password: true, generate: false})' in app      # (the confirm-your-password box has no Generate button, the owner, 2026-10-16)


def test_the_settings_frame_keeps_its_old_width_when_the_row_of_tabs_gets_shorter():
    """The owner, 2026-10-16: with fewer tabs the frames of Appearance and About shrank - they are as wide as before (never narrower than SET_W_MIN)."""
    app = _web("app.js")
    assert "const SET_W_MIN = 880;" in app and 'Math.round(Math.max(SET_W_MIN, right - left + 40,' in app


def test_the_settings_frame_is_one_taller_height_and_about_has_room_for_its_boxes():
    """The owner, 2026-10-16: the sizes of About & update got mixed up (cut texts, a table running into itself) and the frame must be longer; every tab's frame is one height."""
    app, css = _web("app.js"), _web("lab.css")
    assert '<div class="abt-wrap">' in app and 'fx-box' not in app.split('const about = sFrame')[1].split('/* security: filled by secLoad */')[0]
    assert "grid-template-columns: repeat(2, minmax(0, 1fr)); grid-template-rows: 156px 316px; gap: 12px; }" in css and "html body #page .set-wrap > .card.sf { min-height: 760px !important; }" in css and '<small class="abt-ds">' not in app and "html body #page .abt-ds, html body #page .abt-note { display: none; }" in css and '<small class="mut abt-note">' not in app and 'disabled title="Looking for a newer version…"' in app and 'aboutBtn(!!u.up_to_date, ' in app and "Manage the panels and their nodes" not in _web("pg_update.js")
    assert "html body #page .tcr-row { display: grid; grid-template-columns: minmax(0, 1fr) auto 132px;" in css and '<span>Installed</span>' not in app and '!have.length ? ["", "not installed", ""]' in app and "html body #page .tcr-v { max-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" in css


def test_the_add_form_starts_the_plain_websocket_at_80():
    """The owner, 2026-10-16: the default port of ws is 80, not 8080."""
    js = _web("pg_kinds.js")
    assert "kd.first_port ? kd.ports[0] : kd.ports.find(p => !core.ports.includes(p)) || kd.ports[0];" in js


def test_the_cores_and_the_pasarguard_lists_sit_in_one_fixed_box_that_scrolls():
    """The owner, 2026-10-16: the panels and nodes of PasarGuard (and the cores) in ONE box of a fixed size that scrolls inside."""
    app, upd, css = _web("app.js"), _web("pg_update.js"), _web("lab.css")
    assert '<div class="tcr-list">' in app and 'onclick="engineCheck()"' not in app and 'Date.now() / 1000 - d.checked_at > 600' in app and 'class="pgu-list"' not in upd and "nodesHtml" not in upd
    assert "html body #page :is(.eng-list, .pgu-list) { flex: 1 1 auto; min-height: 0;" in css and "overflow-y: auto;" in css


def test_no_check_buttons_in_the_about_boxes_they_look_by_themselves():
    """The owner, 2026-10-16: Tunnel cores and PasarGuard have no Check button - they are asked again by themselves."""
    app, upd = _web("app.js"), _web("pg_update.js")
    assert 'onclick="engineCheck()"' not in app and "> 600)" in app and 'onclick="pgUpdLoad(true)"' not in upd
    assert "pgu.timer = setTimeout(() => { if ($(\"#pgu-box\")) pgUpdLoad(true); }, 600000);" in upd and "Date.now() - pgu.at > 600000" in upd


def test_the_update_card_goes_on_from_the_server_and_never_claims_a_new_version_while_it_runs():
    """The owner, 2026-10-17: "the percentage starts again from the beginning when the page is refreshed" and "while the update is not finished it shows that a new update exists"."""
    app, css = _web("app.js"), _web("lab.css")
    assert 'api("/api/system/update/progress")' in app and "ABOUT_STEPS" not in app and "aboutWatch(p);" in app and "aboutWatch({percent: 2});" in app      # (only the file is asked while it runs, not GitHub)
    assert "window.aboutWatch = p0 =>" in app and "shown = server" in app                      # (the bar starts at the number the server says, not at 1)
    assert 'if (p.state === "running") { aboutPill(p.to ? "Updating to " + p.to : "Updating", "busy"); aboutBtn(true, "An update is running"); aboutWatch(p); return; }' in app
    assert 'aboutPill("Could not reach GitHub", "warn"' in app and "Last update did not finish (" in app and "u.checked" in app
    assert "html body #page .abt-pill.busy {" in css and 'html[data-mode="light"] body #page .abt-pill.busy {' in _web("light.css")


def test_the_update_and_xray_buttons_of_the_nodes_have_one_size():
    """The owner, 2026-10-16: the sizes of the Update / Xray buttons of the PasarGuard nodes are fixed."""
    css = _web("lab.css")
    assert "html body #page .abt-pg .pgu-a .sm, html body #page .abt-pg .pgu-a button { flex: none; box-sizing: border-box; width: 58px; height: 24px;" in css and "html body #page .abt-pg .pgu-prow > button { flex: none; box-sizing: border-box; width: 66px; height: 24px;" in css


def test_the_cards_of_the_kit_menu_stand_apart():
    """The owner, 2026-10-16: a gap between the cards of the kit menus (the server lists of Create tunnel)."""
    css = _web("lab.css")
    assert "html body .nk-dd .nk-dd-i { margin: 0 0 6px; border: 1px solid rgba(255, 255, 255, .07); border-radius: 14px; background: #141c2f; }" in css


def test_the_tunnel_window_is_built_like_the_server_window():
    """The owner, 2026-10-16: "rebuild this box and make it exactly like the server box": the avatar, the name, the two servers and the type in the header; the alerts switch and ONE menu; the tabs Overview | Monitor; the banner, the boxes, the strip."""
    app, lab, css = _web("app.js"), _web("lab.js"), _web("lab.css")
    assert 'showModal(who, `<div id="tun-detail-${t.id}">${tunWinHtml(t)}</div>`, "wide srvwin tunwin"' in app and 'labKebab("tun", t.id, "Actions of " + t.name)' in app and 'class="srv-sw ${muted ? "" : "on"}"' in app
    assert "const TUN_SECS = [[\"overview\", \"Overview\"], [\"monitor\", \"Monitor\"]];" in app and "function tunBanner(t) {" in app and "async function tunStrip(id) {" in app and "window.tunWtab = k =>" in app and "function tunAfter(t)" in app
    assert "function tunBar(" not in app and "function detailRow(" not in app and "function tunPartHtml(" not in app and "loadTunnelCharts(id); return; } }" not in app
    assert 'if (ctx === "tun") return tunMenuItems(id);' in lab and "function tunMenuItems(id) {" in lab and 'labIt("Remove tunnel…", "trash"' in lab and "{danger: true}" in lab
    assert "html body #modal .modal.srvwin.tunwin { min-height: min(776px, calc(100vh - 96px)); }" in css and "html body #modal .mh-flag.mh-tun {" in css


def test_the_sign_in_page_is_rebuilt_in_the_kit_look_with_an_eye_on_every_password_box():
    """The owner, 2026-10-16: the sign-in page built again from the start in the look of the kit, an eye (show / hide) on the password boxes; no inline handler on it."""
    index, app, css = INDEX, _web("app.js"), _web("login.css")
    main = (WEB.parent / "main.py").read_text(encoding="utf-8")
    block = index[index.index('<div id="login"'):index.index('<div id="app"')]
    assert 'class="lg-card"' in block and block.count('class="lg-eye"') == 3 and 'href="/static/login.css"' in index and '"login.css"' in main
    assert "onclick=" not in block and "onsubmit=" not in block and 'autocomplete="current-password"' in block and block.count('autocomplete="new-password"') == 2 and 'autocomplete="one-time-code"' in block and 'name="user" value="admin" autocomplete="username"' in block
    assert "function lgEye(b, on) {" in app and "if (ls.busy) return;" in app and 'getModifierState("CapsLock")' in app and 'btns.forEach(b => { b.disabled = true; });' in app and "lgMsg(" in app and "go(state.page);" in app and "go = [...form" not in app
    assert "html body .lg-in:focus-within { border-color: var(--uk-blue);" in css and "html body .lg-eye[aria-pressed=\"true\"] .e-off { display: block; }" in css and 'html[data-mode="light"] body .lg-card' in css and "inset-inline-end" in css


def test_the_dashboard_has_the_getting_started_card_and_no_empty_slots():
    """The owner, 2026-10-16: redesign the dashboard; a new panel asks the API keys at the start (GET /api/setup)."""
    app, css = _web("app.js"), _web("lab.css")
    assert "function setupCard(su) {" in app and 'api("/api/setup").catch(() => null)' in app and "${setupCard(su)}" in app and "window.setupSave = async (e, kind) =>" in app and "dashFree" not in app and "free space" not in app
    assert 'onsubmit="return setupSave(event, \'telegram\')"' in app and 'onsubmit="return setupSave(event, \'ai\')"' in app and 'onclick="setupShow()"' in app and "su && su.dismissed && su.done < su.total" in app
    assert "html body #page .dash-setup {" in css and "html body #page .su-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; align-items: start;" in css and "html body #page .dash-cols > .card { height: 376px;" in css


def test_the_light_theme_sheet_holds_only_light_rules_and_loads_last():
    """The owner, 2026-10-16: every element and font of the light theme clear. light.css is loaded after every sheet and every rule in it is a light-mode rule (the dark theme is untouched)."""
    index, main = INDEX, (WEB.parent / "main.py").read_text(encoding="utf-8")
    css = _web("light.css")
    assert index.index('href="/static/login.css"') < index.index('href="/static/light.css"') and '"light.css"' in main
    assert all(index.index('href="/static/light.css"') > index.index(f'href="/static/{n}"') for n in ("app.css", "lab.css", "doctor.css", "fluid.css", "uikit.css", "pg_kinds.css"))
    body = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    for chunk in body.split("}"):
        if "{" not in chunk:
            continue
        selector = chunk.split("{", 1)[0].strip()
        assert 'data-mode="light"' in selector, selector[:120]      # a rule that is not scoped to the light theme would change the dark one
    assert "--mut: #4d5b7c" in css and "--bad: #b3123a" in css and "--warn: #a15c00" in css and "--ok: #0a7a52" in css
    assert ".toolbar.joined button:not(.cta)" in css and ":hover { background-color: #eaf1fe !important;" in css      # the dark navy hover of the toolbar buttons was dark text on navy
    assert 'html[data-mode="light"] body #modal :is(button.pri, button.primary, .cta) {' in css and "color: #fff !important;" in css


def test_the_dashboard_is_one_log_box_with_search_history_and_categories():
    """The owner (2026-12-02): the three boxes (health, problems, activity) became ONE log box - everything logged, nothing deleted, with a history, a search and categories."""
    app, box, css, html = _web("app.js"), _web("logbox.js"), _web("logbox.css"), _web("index.html")
    assert 'id="lb-slot"' in app and "lbMount(s)" in app and "window.lbMount" in app and "Infrastructure health" not in app and "problemsCard" not in app and "actHead" not in app
    assert "lbShow('problems')" in app                                      # the Problems chip on top opens the rows that are problems
    assert 'id="lb-q"' in box and "lbTab('history')" in box and "lbTab('live')" in box                                  # search, History, Live
    assert "/api/events/summary" in box and "/api/events/export" in box and "/api/events/\" + id" in box               # the counts under the chips, the CSV, the technical detail of one row
    assert '["failed", "Failed"' in box and '["incomplete", "Not finished"' in box                                      # failed and unfinished operations are chips of their own
    assert "S.rows.concat(r.events)" in box and "S.fresh" in box and "document.hidden" in box                           # Load more; new rows light up; nothing is asked while the page is hidden
    assert '<link rel="stylesheet" href="/static/logbox.css">' in html and '<script src="/static/logbox.js"></script>' in html and '<script src="/static/i18n.fa.log.js"></script>' in html
    assert "html body #page .lb-r {" in css and "inset-inline" in css and 'html[data-mode="light"] body #page .lb {' in css          # one row grid; mirrors in Persian; has its light look


def test_the_categories_of_the_log_are_one_drop_down():
    """The owner (2026-12-17): the two rows of category chips become one drop-down box; an open list is not written again, and a redraw of the Dashboard does not take the box out and put it back."""
    box, css = _web("logbox.js"), _web("logbox.css")
    assert '<select class="lb-catsel" id="lb-cat"' in box and 'onchange="lbCat(this.value)"' in box and not re.search(r"lb-cats\b", box + css)      # (the row of chips and its style are gone)
    assert "el === document.activeElement) return;" in box and "el.nkHtml !== html" in box and 'onblur="lbCats()"' in box
    assert "if (S.node.parentNode !== slot) slot.replaceChildren(S.node);" in box
    assert "html body #page .lb select.lb-catsel {" in css and 'html[data-mode="light"] body #page .lb select.lb-catsel' in css


def test_the_dashboard_has_a_small_card_beside_the_log_with_only_the_connection_of_the_tunnels():
    """The owner (2026-12-05): next to the log box, a small dashboard that shows only the connection state of the tunnels."""
    app, css, fa = _web("app.js"), _web("logbox.css"), _web("i18n.fa.log.js")
    assert '<div class="dash-row"><div id="lb-slot"></div>${tunnelsCard(tl)}</div>' in app                         # the log and the card side by side, drawn from the tunnels the page already read
    assert 'up: ["green", "Connected"]' in app and 'degraded: ["yellow", "Unstable"]' in app and 'down: ["red", "Disconnected"]' in app      # the connection, in words; "Down" is the download in the Persian dictionary
    assert "const rank = {down: 0, degraded: 1" in app and "go('tunnels','list');state.open=${t.id};refresh()" in app    # the broken ones first; a click opens the tunnel
    assert "tnScroll" in app                                                                                          # the page draws itself again every few seconds: the list keeps its place
    assert "html body #page .tn-card {" in css and "html body #page .dash-row {" in css and 'html[data-mode="light"] body #page .tn-card' in css and ".tn-card { order: -1;" in css.replace("html body #page ", "")
    assert '"Tunnel connections"' in fa and '"Disconnected"' in fa


def test_the_page_tells_the_panel_about_its_script_errors_and_copies_the_diagnostics():
    """Review 2026-10-16: a script error vanished in the owner's browser; and a bug report had no single page of facts."""
    app, css = _web("app.js"), _web("lab.css")
    assert 'fetch("/api/client-error", {method: "POST"' in app and 'window.addEventListener("unhandledrejection"' in app and 'window.addEventListener("error"' in app and "sent >= 5 || seen.has(key)" in app and "ResizeObserver loop" in app and "Failed to fetch|NetworkError|Load failed|not logged in" in app and "enginesLoad().catch(() => {}); return; }" in app and 'r.name === "AbortError"' in app
    assert "window.abtDiag = async () =>" in app and 'api("/api/system/diagnostics")' in app and "navigator.clipboard.writeText(txt)" in app and 'class="sm abt-diag" onclick="abtDiag()"' in app
    assert "html body #page .abt-foot > button.abt-diag {" in css and "html body #page .abt-foot > span:nth-last-child(2) {" in css


def test_the_cores_box_does_not_ask_for_a_button_that_is_gone():
    """The Check button of the cores was taken away (the check runs by itself): its empty text and its status no longer say "press Check"."""
    app = _web("app.js")
    assert "press Check" not in app and "Press “Check for updates”" not in app and "it happens by itself, in a moment" in app


def test_the_add_table_has_an_emoji_on_every_drawer_short_names_and_a_row_to_add_a_protocol():
    """The owner, 2026-10-16: "write the names short, e.g. ws+tls", "every protocol its own emoji (VLESS, VMess ...)" and "let the user add other protocols to the table too"."""
    js, css = _web("pg_kinds.js"), _web("pg_kinds.css")
    assert "function pgKindDrawers(o)" in js and '<i class="pg-dr-i" aria-hidden="true">${pgKindFamIcon(f)}</i>' in js and "const pgKindFamIcon = f =>" in js and "(o.families || [])" in js and "o.kinds.filter(k => k.family === f.id)" in js          # one drawer per family, its own picture (a thin line icon of the kit; an emoji of your own is shown in black and white)
    from nikatel.services import pg_kinds
    icons = re.search(r"PG_CUST_ICONS = \[(.*?)\]", js).group(1)
    assert re.findall(r'"([a-z]+)"', icons) == list(pg_kinds.ICONS) and all(f"""["{k}", '<""" in js for k in pg_kinds.ICONS)      # the picker offers the icons of the server's list, and every one of them is drawn
    assert 'const pgKindShort = k => String((k && (k.short || k.title)) || "");' in js and "<span>${esc(pgKindShort(k))}</span>" in js and 'title="${esc(k.title + (k.note ? " — " + k.note : ""))}"' in js      # the short name on the button, the long one in its tooltip
    assert 'onclick="pgKindCustom()"' in js and "Add protocol</span></button>" in js and 'd.dataset.p' in js and "kd.family === d.dataset.p" in js          # the last row of the drawers adds a protocol; the drawer of a chosen kind opens
    for fn in ("pgKindCustom", "pgCustSave", "pgCustSync", "pgCustVia", "pgCustExample", "pgKindCustomDel"):
        assert f"window.{fn} = " in js, fn

    assert 'class="sm danger" onclick="pgKindCustomDel(pgKind.k)"' in js and "kd.custom ?" in js          # Edit and Delete sit on the note of a protocol of your own, and only there
    assert "protocol: g(\"protocol\"), network: g(\"network\")" in js and "b.text = f.elements.text.value" in js and '"/kinds/custom"' in js and "`/kinds/custom/${encodeURIComponent(kid)}`" in js
    assert "const pgKindLinkOwn = p =>" in js and "pgKindLinkKind(p) || pgKindLinkOwn(p)" in js          # a pasted link finds a protocol of your own too
    assert ".pg-kind-addp {" in css and ".pg-dr-i .pg-dr-e {" in css and "filter: grayscale(1)" in css and ".pg-kn-a {" in css and ".pg-cust-via {" in css and ".pg-ico.on {" in css
    assert js.index("window.pgKindCustom = ") > js.index("function pgKindDone(out)")          # (the form of a protocol of your own comes after the Add form: its fields are not part of the one the Add form tests read)


def test_every_subscription_config_has_a_switch_and_the_menu_modify_disable_duplicate_remove():
    """The owner, 2026-10-16: "for every config an on/off switch, edit and delete", and his picture of the menu: Modify, Disable, Duplicate, a line, Remove in red."""
    js, hosts, lab, app = _web("pg_kinds.js"), _web("pg_hosts.js"), _web("lab.js"), _web("app.js")
    row = js.split("const pgKindRow = x =>", 1)[1].split("const pgKindHostOf", 1)[0]
    assert "pgSw(!x.disabled, \"pgKindHostSw(this)\"" in row and 'onclick="pgKindHostMenu(this, event)"' in row and "${LAB_DOTS}" in row and 'class="lab-kb"' in row and "pg-ks-s" not in js          # the switch and the "⋯" button; the old on/off badge is gone
    menu = js.split("window.pgKindHostMenu = ", 1)[1].split("const pgKindHostSet", 1)[0]
    assert menu.index('labIt("Modify", "edit"') < menu.index('x.disabled ? "Enable" : "Disable"') < menu.index('labIt("Duplicate", "copy"') < menu.index("labSep") < menu.index('labIt("Remove", "trash"') and "{danger: true}" in menu
    assert "pgHostOpen(+pn.id, +x.key)" in menu and "pgHostClone(+pn.id, +x.key)" in menu and "pgHostDelete(+pn.id, +x.key, x.remark" in menu          # the same windows and calls as the Hosts tab: nothing is written twice
    icons = lab.split("const LAB_P = {", 1)[1].split("};", 1)[0]
    assert " off: '" in icons and " on: '" in icons and " copy: '" in icons
    assert hosts.count("pgHostsDone();") == 4 and "refresh(); } catch" not in hosts and "const pgHostsDone = () => { if (!(window.pgKindHostsDone && pgKindHostsDone())) refresh(); };" in hosts          # after a save, a copy, a delete or a restore the Add tab reads its list again - the form keeps what was typed
    assert "window.pgKindHostsDone = () => { if (!$(\"#pg-kind-subs\")) return false;" in js and "l.scrollTop = top;" in js
    assert 'state.build = document.querySelector("#pg-kind-page #pg-kind-form") ? "kinds" : null;' in app          # closing a window never lets the page draw itself again over the Add form


def test_adding_a_server_moves_nothing_and_says_what_is_being_done_from_the_first_moment():
    """The owner, 2026-10-16: "when you add a server the page jumps several times" and "the status of the server is not clear at all - from the very first moment show what is being done"."""
    lab, css, app = _web("lab.js"), _web("lab.css"), _web("app.js")
    assert 'class="lbox lab-box0"' in lab and "const labBox = shown =>" in lab and '<div id="lab-list">${labBox(shown)}</div>' in lab and ".lab-box0 { display: grid; place-items: center; }" in css      # the empty page is a box like the list: the first row changes nothing around it
    assert 'class="lab-list"' not in lab and '"lab-list"' not in lab.replace('id="lab-list"', "") and "\n.lab-list {" not in css      # (no second look for the empty page)
    assert "function labPatch()" in lab and "morphNode(tr, tpl.firstElementChild)" in lab and "morphHtml(st, labStatsHtml(shown))" in lab and "async function labTick()" in lab and "if (!labPatch()) refresh(true);" in lab      # the rows are rewritten where they stand
    assert "window.labFollow = (secs = 0) =>" in lab and "async function labFollowStep()" in lab and "setTimeout(labFollowStep, 1500)" in lab and "const labWaiting = s =>" in lab
    assert 'labBusyHtml({what: "node", detail: "Waiting for the first reading…"})' in lab and "labUnread(s) && !noLogin(s)" in lab      # a server that was never read says so
    assert ".lab-chip b { display: inline-block; min-width: var(--cw, 3ch);" in css and ".lab-chip.c-cpu b { --cw: 4ch; }" in css      # the numbers of the chips have their own room
    assert "window.labRoleOf = labRoleOf;" in lab      # the tag Iran / Foreign decides the role at once (it was never found: a top-level const is not on window)
    save = app.split("window.saveServer = async (e, id) => {", 1)[1].split("window.srvPassword", 1)[0]
    assert "/onboard" in save and 'const first = id ? ["gre"] : ["read", "gre"]' in save and 'f.get("x_cores") === "on"' in save and "labFollow(30)" in save and "labFollow(20)" in save and "/gre-check" not in save
    assert "if (later && cores && connected) await prep([\"cores\"]);" in save and "submit.textContent = id ? \"Saving…\" : \"Adding…\"" in save and "r.online === true" in save      # the cores come last after a node or extras; the button says Adding…; a key that does not log in is told
    assert 'name="x_cores" type="checkbox"' in app and 'name="x_cores" type="checkbox" checked' not in app and "Put the tunnel cores on it now" in app      # the tick of the Add form is NOT ticked (1.69.23, the owner: "the cores come with the first tunnel, not with the adding of the server")


def test_the_cores_box_has_no_button_one_word_of_state_per_core_and_a_server_has_tunnel_cores_in_its_menu():
    """The owner, 2026-10-16: "why are Paqet, Chisel and Xray not installed? They should install by themselves": a new server gets them at once; one added before gets them from the menu of the server ("Tunnel cores...").
    2026-10-17: no Install button, an Update button instead of "Up to date"; 2026-11-04 (his picture of the card): "neat, MacBook-like, no extra information - the Doctor always updates by itself, remove the buttons": ONE word per core."""
    app, lab, css = _web("app.js"), _web("lab.js"), _web("lab.css")
    row = app.split("const row = (k, e) => {", 1)[1].split("box.innerHTML", 1)[0]
    assert "⬇ Install" not in app and "?missing=true" not in app and "engineUpdate" not in app and "enginesLoad.last" not in app and "<button" not in row
    assert '["ok", "✓ Up to date", ((au.tested || {})[k] || {}).text || ""]' in row and '"tonight"' in row and '"held back"' in row and '<span class="eng-act">' not in row            # (one word: "Up to date", "tonight", "held back", "updating…")
    assert "<span>Core</span><span>Newest</span>" not in app and "unreachable" in row                                                                 # (no header row: "1 unreachable" is the tip of the row, not a line of text)
    assert "html body #page .tcr-s { display: inline-flex; align-items: center; justify-content: flex-end;" in css and "html body #page .abt-pg .pgu-row:not(.pgu-hd) { min-height: 36px; }" in css and "html body #page .abt-pg .pgu-prow { min-height: 38px; padding-top: 5px; padding-bottom: 5px; }" in css      # (the PasarGuard card keeps its own buttons)
    assert 'labIt("Tunnel cores…", "box", () => srvCores(s.id, nm))' in lab and "window.srvCores = async (id, name) =>" in lab and 'steps: ["cores"]' in lab
    install = (WEB.parent.parent / "install.sh").read_text(encoding="utf-8")
    assert "downloads the tunnel cores" in install and "engines" in install

def test_the_ai_models_have_a_row_each_and_the_page_knows_every_ai_of_the_server():
    """The owner, 2026-10-16: "add the other AI models too: DeepSeek, ChatGPT, Grok, Gemini and more" - one row for each AI (its key, its model, whether it is the one in use), five always there, the rest from "Add another AI"."""
    from nikatel.services import ai

    app, css = _web("app.js"), _web("lab.css")
    ids = list(ai.PROVIDERS)

    def keys(name):
        return re.findall(r'(\w+): "', re.search(r"const " + name + r" = \{(.*?)\};", app, re.DOTALL).group(1))

    assert keys("AIM_C") == ids and keys("AIM_M") == ids                                  # every AI of the server has its colour and its two letters
    main = re.search(r"const AI_MAIN = \[(.*?)\];", app).group(1)
    assert re.findall(r'"(\w+)"', main) == ids[:5] and keys("AIM_N") == ids[:5] and all(f'{k}: "{ai.PROVIDERS[k]["name"]}"' in app for k in ids[:5])
    assert 'const aiShown = aiCat.filter(c => c.has_key || AI_MAIN.includes(c.id) || aiOpen.has(c.id))' in app and '<div class="aim-list">${aiShown.map(aiRow).join("")}</div>' in app and 'onsubmit="return aiSave(event, \'${c.id}\')"' in app
    assert '<div class="aim-f">${fIc(SI.key,' in app and "c.custom ? fIc(SI.link," in app and 'data-pid="${c.id}"' in app and 'onclick="aiUse(\'${c.id}\')"' in app and 'onclick="aiTest(\'${c.id}\')"' in app and "onclick=\"aiForget('${c.id}', '${esc(c.name)}')\"" in app
    for fn in ("aiSave", "aiTest", "aiUse", "aiForget", "aiAddMenu", "aiFold"):
        assert f"window.{fn} = " in app, fn

    assert '${aiExp.has(c.id) ? " open" : ""}' in app and 'class="aim-ch" aria-expanded="${aiExp.has(c.id)}"' in app and "(state.aiExp || (state.aiExp = new Set())).add(c.id)" in app      # every AI is a box that folds: the head shows, the key and the model open under it
    assert "html body #page .aim:not(.open) .aim-f { display: none; }" in css and "html body #page .aim.open .aim-ch svg { transform: rotate(180deg); }" in css
    assert "html body #page .sf button.aim-ch:not(.eye):not(.mini) {" in css and "html body #page .sf .aim-f .nk-combo .nk-combo-b:not(.eye):not(.mini) {" in css      # both arrows are flat and small: the generic button rule of the Settings page does not make them raised squares

    assert 'api("/api/settings/ai/use", {method: "POST", body: JSON.stringify({provider: pid})})' in app and 'aiPath(pid) + "/test"' in app and "const aiPath = pid => `/api/settings/ai/providers/${encodeURIComponent(pid)}`;" in app
    assert 'AI_MAIN.map(k => `<option value="${k}">${esc(AIM_N[k])}</option>`)' in app and "/api/settings/ai/providers/${encodeURIComponent(f.provider ? f.provider.value : \"anthropic\")}" in app      # the first-run card asks which AI the key is for
    assert "html body #page .aim { display: grid;" in css and "html body #page .aim-i" in css and "html body #page .abf {" in css and "html body #page .ab-b.flush {" in css and "color-mix(in srgb, var(--c) 16%, transparent)" in css


def test_the_boxes_of_api_and_key_are_cards_with_labelled_fields():
    """The owner, 2026-10-16: "put each part in a box so it is more orderly": a head (tile, name with its state, the buttons on the right) and the fields under it, each with its name above."""
    app, css = _web("app.js"), _web("lab.css")
    assert "const abF = (label, inner, cls = \"\") =>" in app and '<form id="${f.id}" class="ab ab-f" onsubmit="return ${f.submit}"><div class="ab-h">${head}</div>${body}</form>' in app
    tg = app.split("const tgBox = abBox(", 1)[1].split("const probeBox", 1)[0]
    assert 'abF("Bot token"' in tg and 'abF("Chat id"' in tg and "pgSw(!!tg.enabled" in tg and "ab-btns" in tg and 'type="submit"' in tg                                   # Save is in the head of its card, the fields are in its body
    probe = app.split("const probeBox = abBox(", 1)[1].split("const instBox", 1)[0]
    assert 'form="probe-form"' in probe and 'abF("Standby probes"' in probe and 'class="ab-grid" onsubmit="return saveProbe(event)"' in probe
    assert "pgSw(" in tg and "<label class=\"ab-sw\">" not in tg and "wrap.hidden" not in app.split("async function apiLoad() {", 1)[1].split("window.tokCreate", 1)[0]
    assert "html body #page .ab-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));" in css and "html body #page .ab-h { display: flex;" in css


def test_the_host_window_is_two_cards_of_rows_with_pills_and_one_size_of_switch():
    """The owner, 2026-10-16: "make this window better and more professional" and "fix the size of my switches so they do not overlap": the ticks (the users' states, ALPN) were drawn as 40 px switches in a label squeezed to 18 px by an old rule."""
    hosts, css, app_css = _web("pg_hosts.js"), _web("pg_admin.css"), _web("app.css")
    assert '<div class="pgh-grid">${where}${sec}</div>' in hosts and 'const row = (name, ctl, hint = "", tag = "label", cls = "") =>' in hosts and '<label class="pgh-chip"><input type="checkbox" name="${name}"' in hosts and 'class="chk"' not in hosts
    for name in ("st", "alpn"):
        assert f'chips("{name}"' in hosts                                                          # pgHostBody reads name="st" and name="alpn" as before
    for name in ("enabled", "use_sni_as_host", "random_user_agent"):
        assert f"""'name="{name}"'""" in hosts
    assert "html body #modal .pgh .pgh-chip input:checked + span {" in css and "html body #modal .pgh .srv-sw:has(input:checked) i {" in css and "width: 40px; min-width: 40px; max-width: 40px; height: 24px;" in css and "html body #modal .pgh .frm-act { position: sticky;" in css
    assert "#modal .kv2 i.chk {" in app_css and "#modal .kv2 .chk {" not in app_css and ".kv2 i.chk { width: 15px;" in app_css                  # the little round badge only: a tick with its words in a row of a window keeps its own size

def test_the_theme_previews_are_small_pictures_of_the_panel():
    """The owner, 2026-10-16: "make the theme previews prettier": each theme is a small panel (sidebar, top bar, two cards, a button) in its own colours, with its name and a line under it; the chosen one has a ring and a tick."""
    app, css = _web("app.js"), _web("lab.css")
    assert '<div class="thm">${THEMES.map(thCard).join("")}</div>' in app and '<s class="sb"></s><s class="tp"></s><s class="c1"></s><s class="c2"></s><s class="bt"></s>' in app and 'class="tsw' not in app and 'class="theme-grid"' not in app
    assert "const thLight = hex =>" in app and 'role="button" tabindex="0"' in app and 'aria-pressed="${LOOK.theme === k}"' in app and "onclick=\"lookSet('theme', '${k}'); refresh()\"" in app
    assert "html body #page .thm { display: grid;" in css and "html body #page .thc.on::after {" in css and "html body #page .thc-pv.lt {" in css and "html body #page .thc-pv .sb::after {" in css

def test_the_tunnel_menu_has_a_speed_test_that_opens_inside_the_window():
    """The owner, 2026-10-16: "a speed test for my tunnels - what speed does a user in Iran get - what the customer holds - the closest possible": in the menu of the tunnel, in the window of the tunnel (Back returns)."""
    lab, app, css = _web("lab.js"), _web("app.js"), _web("lab.css")
    menu = lab.split("function tunMenuItems(id) {", 1)[1].split("function labNodeParts", 1)[0]
    assert menu.index('labIt("Health check"') < menu.index('labIt("Speed test…", "monitor"') < menu.index('labIt("Restart…"') and "tunSpeed(t.id, t.name)" in menu
    assert "window.tunSpeed = async (id, name) =>" in app and "window.tunSpeedRun = async id =>" in app and "function tunSpeedResult(r, cap) {" in app and 'name="sp-mode"' in app
    assert 'api(`/api/tunnels/${id}/speed`, {method: "POST", body: JSON.stringify({mode})})' in app and "followStory(r.action_id, box, 400)" in app and 'onclick="tunBack(${id})"' in app.split("window.tunSpeed = ", 1)[1]
    assert "html body #modal .spd-opts {" in css and "html body #modal .spd-b.cap u" in css and "html body #modal .spd-res.fair .spd-g" in css


def test_the_forward_chisel_is_offered_in_the_build_form_and_known_by_the_tests():
    """The forward Chisel (the Iran server dials) of 1.59.2: a row in the guide, a hint in the drop-down, the kind keys of the pair test, and the label of the column."""
    app = _web("app.js")
    assert '"chisel:fws": "Iran dials: fast downloads", "chisel:fwss": "Iran dials: fast downloads, TLS"' in app and 'Customers\' downloads are slow", "Chisel · Forward WebSocket", "chisel", "fws"' in app
    assert '{wss: "chisel:tls", fws: "chisel:fwd", fwss: "chisel:fwdtls"}[trn] || "chisel"' in app
    assert '"chisel:fwd": "Chisel · forward WebSocket", "chisel:fwdtls": "Chisel · forward TLS WebSocket"' in app
    assert '["direct", "forward"].includes((t.record || {}).direction)' in app


def test_the_paqet_form_takes_the_window_and_the_buffer_and_the_mtu_stops_where_it_carries():
    """1.59.2: the Paqet window and buffer are fields of the form (one window for both directions, one buffer for a stream, the SMUX buffer twice that); the MTU stops at 1400."""
    app = _web("app.js")
    assert 'num("mtu", "KCP MTU", 1350, 500, 1400, "(1450 and more carry nothing)")' in app
    assert 'num("window", "Window (packets)", 4096, 128, 65535' in app and 'num("buffer_mb", "Buffer (MB)", 8, 1, 128' in app
    assert 'if (w) body.opts.rcvwnd = body.opts.sndwnd = w;' in app and 'body.opts.streambuf = mb * 1048576; body.opts.smuxbuf = mb * 2097152;' in app


def test_the_pages_read_the_loss_of_a_tunnel_through_one_function():
    """1.60.0: every ping lost while the tunnel carries data is "no ping", never "100 % of the data is lost" (the Doctor's page said so for a tunnel that worked)."""
    app = _web("app.js")
    assert "const tunLoss = t => {" in app and "if (l != null && l >= 100 && t.state === \"up\") return {v: null, blocked: true};" in app
    assert 'lossy = tl.filter(t => t.state === "up" && (tunLoss(t).v || 0) >= SHOW_LOSS)' in app and "Math.round(tunLoss(t).v || 0)} % of the packets lost" in app and "(tunLoss(t).v || 0) >= LOSS_SEVERE" in app
    assert 'l.blocked ? "no ping" : "—"' in app and "const l = tunLoss(t)" not in app.split("const pingCell = t => {", 1)[0] and "l = tunLoss(t)" in app.split("const pingCell = t => {", 1)[1].split("const row = t => {", 1)[0] and "const lossTip = t =>" in app and "the path between its two servers (ping)" in app
    assert "const tunSev = t => { const loss = tunLoss(t).v || 0;" in app
    assert ".tlink .loss.blk {" in _web("lab.css")


def test_the_tunnel_table_has_the_lamp_before_the_name_and_the_bandwidth_in_place_of_the_status():
    """The owner, 2026-10-16: "the status lamp goes behind the name of every tunnel, and instead of the status show the bandwidth of the tunnel, very simply; when it drops, the Doctor looks at it by itself and we understand"."""
    app, css, lab = _web("app.js"), _web("lab.css"), _web("lab.js")
    row = app.split("const row = t => {", 1)[1].split("const creating = false;", 1)[0]
    assert '<td class="name"><i class="tun-lamp ${esc(t.state)}"' in row and '<td class="bwc" data-tid="${t.id}">${bwCell(t)}</td>' in row and "stText(t)}</span>" not in row.split('<td class="bwc"', 1)[0].split('<td class="name">', 1)[1].split("</td>", 1)[1]
    assert "<thead><tr><th data-fit=\"196\">Tunnel${srt(\"name\")}</th><th data-min=\"176\">Type${srt(\"type\")}</th><th>Status</th>" not in app and '<thead><tr><th data-fit="196">Tunnel${srt("name")}</th><th data-min="176">Type${srt("type")}</th><th class="bwh" data-prio="1" data-min="168" title="Shown only when there is something to see' in app and '<span class="bwh-in">Bandwidth<em>Mb/s</em>${srt("bw")}</span></th>' in app
    assert "<small><i>capacity</i>" not in app                                                    # the header says the word and the unit, nothing else (the owner, 2026-10-17: "write only mb/s here"); the legend is in the tooltip
    cell = app.split("const bwCell = t => {", 1)[1].split("const row = t => {", 1)[0]
    assert "workMap.has(t.name)" in cell and "cutTag(t)" in cell and 'bwMeterFor(t) + sbNote(t) + why' in cell and 'const prob = stall || b.state === "drop" || b.state === "slow";' in cell and "bwx" not in cell and "bwUse(t)" not in cell      # (1.69.50: EMPTY while the tunnel is fine - the numbers are in the window of the tunnel)
    capcell = app.split("const bwCap = t => {", 1)[1].split("/* the numbers of what the users use change by themselves", 1)[0]
    assert "▼" not in capcell and "<em>" not in capcell and "b.state === \"drop\" ? \"drop\" : b.state === \"slow\" ? \"slow\" : \"ok\"" in capcell and "b.state === \"low\"" not in capcell      # one number, red only for a drop or a stall (a "low" one is not coloured any more, 1.64.5; a VERY SLOW one is amber, 1.69.14); no second red number in the row
    assert "const bwFmt = v =>" in app and "const bwTip = t =>" in app and "const bwWhy = t =>" in app and "[\"drop\", \"slow\"].includes((t.bw || {}).state)" in app
    assert 'slow = tl.filter(t => t.state === "up" && ["drop", "slow"].includes((t.bw || {}).state) && bwHurts(t) && !lossy.includes(t))' in app and 'bwFelt(t) || b.state === "slow" ? esc(bwWhy(t))' in app and 'slow.map(t => row(t, "slow"))' in app
    assert "kinds=fix,autopilot,balance,underuse,move,speed" in app and 'a.action === "speed" && /Where the problem is/.test' in app and "window.bwMeasure = async id =>" in app and 'api(`/api/tunnels/${id}/bandwidth`, {method: "POST"})' in app
    assert 'id="tun-bwbox-${t.id}">${tunBwBoxInner(t)}' in app and 'kv("Traffic", ' not in app and 'onclick="bwMeasure(${t.id})"' in app
    assert "html body #page .tun-tbl td.name .tun-lamp {" in css and "--tun-start: calc(var(--tun-pad) + var(--tun-dot) + var(--tun-gap))" in css and ".tun-tbl .bwcap.drop b" in css and "html body #page .tun-tbl td.bwc" in css
    assert "Speed test…" in lab                                                                   # (the menu of a tunnel is as it was)

def test_the_doctor_says_what_the_users_get_and_asks_for_the_links_it_lacks():
    """1.61.0 (the owner, 2026-10-16: "I want the Doctor to truly say whether the user gets a quality internet"): the grade of what the configs through a tunnel do comes into the tunnel window, the
    tip of the bandwidth cell and the Doctor page (a row "users"); the configs that ride no known tunnel are counted with a button that ties them to one (the Configs page is switched off)."""
    app = _web("app.js")
    assert "const uxTip = t =>" in app and "const uxWhy = t =>" in app and "+ uxTip(t);" in app and "esc(uxWhy(t))" in app
    assert 'users = tl.filter(t => t.state === "up" && ["poor", "bad"].includes((t.ux || {}).grade)' in app and 'users.map(t => row(t, "users"))' in app and "const tunUsersCell = t =>" in app and 'kv("Users", ' not in app      # (the Users row has its own row in the summary table of the window, see the test of the table)
    assert "const usersNote = u => u && u.total > u.linked ?" in app and "${usersNote(dc && dc.users)}" in app and 'onclick="apLinkConfigs()"' in app
    assert "window.apLinkConfigs = async () =>" in app and "window.apLinkSave = async () =>" in app and 'api("/api/configs/" + s.dataset.cid, {method: "PUT", body: JSON.stringify({tunnel: s.value})})' in app
    assert 'api("/api/doctor"), api("/api/configs"), api("/api/tunnels")' in app


def test_the_cut_of_a_tunnel_is_a_tiny_tag_that_says_which_end_and_a_tunnel_without_a_number_says_why():
    """The owner, 2026-10-16: not a red dot and "GRE link cut" but a small red tag that says which end is cut ("foreign link"); "some tunnels show no bandwidth", "it shows connected but has no bandwidth"."""
    app, css = _web("app.js"), _web("lab.css")
    cell = app.split("const bwCell = t => {", 1)[1].split("const row = t => {", 1)[0]
    assert "const CUT_TAGS = [" in app and "const cutTag = t =>" in app and "stShort" not in app and "WHY_SHORT" not in app
    assert '<span class="cut-tag ${t.state === "down" ? "" : "unk"}"' in cell and 'class="st ${t.state === "down" ? "down" : "unknown"} why"' not in cell
    capcell = app.split("const bwCap = t => {", 1)[1].split("/* the numbers of what the users use change by themselves", 1)[0]
    assert "bwPending(t)" in capcell and "measuring…" in capcell and "stall = b.down != null && capOf(t) < BW_STALL" in capcell and "stall || b.state === \"drop\" ? \"drop\"" in capcell      # a stall (0 Mb/s) reads the same red as a drop: the "no data" sentence is in the tooltip, not a second word in the row (1.69.14: the line is the Doctor's own, 0.5 - not 1)
    assert "const bwPending = t => !(t.bw || {}).error &&" in app and 'NO DATA moved in the test' in app and "No data moves through this tunnel under load" in app and 'b.error ? "Could not be measured: "' in app
    assert ".tun-tbl .cut-tag {" in css and ".tun-tbl .cut-tag.unk" in css and ".tun-tbl .bwcap.pend" in css and 'html[data-mode="light"] body #page .tun-tbl .cut-tag {' in css
    assert 'udp: "the GRE link of this tunnel, counted with UDP packets' in app                      # a link that drops ping shows the loss the bandwidth test counted with UDP, not "no ping"


def test_the_page_paints_red_only_where_the_doctor_sees_a_stall_and_a_very_slow_tunnel_has_its_own_word():
    """The owner, 2026-10-19: a tunnel that tested 0.6 and 0.8 Mb/s showed RED and the Doctor did nothing - the page painted red under 1 Mb/s, the Doctor saw a stall only under 0.5 and a drop only against a usual level
    that a new or always-slow tunnel never has. The page now uses the Doctor's own lines, and a tunnel the Doctor calls VERY SLOW is amber with its sentence."""
    import re

    from nikatel.services import bandwidth

    app, css = _web("app.js"), _web("lab.css")
    m = re.search(r"const BW_STALL = ([\d.]+), BW_SLOW = ([\d.]+);", app)
    assert m and float(m.group(1)) == bandwidth.STALL_MBPS and float(m.group(2)) == bandwidth.SLOW_MBPS            # (the same lines on the page and in the Doctor: one test keeps them so)
    assert "b.down < 1" not in app and "b.down < BW_STALL" in app
    capcell = app.split("const bwCap = t => {", 1)[1].split("/* the numbers of what the users use change by themselves", 1)[0]
    assert 'b.state === "slow" ? "slow" : "ok"' in capcell and "html body #page .tun-tbl .bwcap.drop b, html body #page .tun-tbl .bwcap.slow b" in css
    assert 'if (b.state === "slow") parts.push("VERY SLOW' in app and 'state === "slow" ? `Very slow:' in app
    assert '(["drop", "slow"].includes((t.bw || {}).state) && bwHurts(t)) ? "sev-yellow"' in app and 'slow = tl.filter(t => t.state === "up" && ["drop", "slow"].includes((t.bw || {}).state)' in app        # the row is looked at, and the Doctor page lists it under "to look at"


def test_the_capacity_and_the_use_are_written_inside_one_bar():
    """The owner, 2026-10-19: "instead of the two numbers over a thin line - a bar with the numbers inside it" (1.69.23): the same markup, the numbers laid over a 22 px bar that is as high as the two lines were."""
    css = _web("lab.css")
    assert 'html body #page .tun-tbl .bwx .bwbar { height: 16px;' in css and 'html body #page .tun-tbl .bwx .bwr { position: absolute; inset: 0;' in css and 'html body #page .tun-tbl .bwx.bwx { position: relative;' in css
    assert "html body #page .tun-tbl .bwcap.drop b, html body #page .tun-tbl .bwcap.slow b" in css and "bwbar.hot" not in css and "bwbar.full" not in css            # (a very slow overall number is red; the bar of the users has one colour, always)
    assert "html body #page .tun-tbl /*" not in css                                                                                                          # (a comment never sits inside a selector)


def test_a_tunnel_a_repair_has_just_removed_keeps_its_row_so_the_page_does_not_jump(tmp_path):
    """The owner, 2026-10-19: "the page jumps when a tunnel is repaired". Measured on the real page (a copy of it in a browser): while the Doctor replaces a tunnel the old one is removed and the new one is not
    recorded for a minute or more - the row was gone and every row under it moved up 46 px and back down at the end. Its last row now stays as a placeholder while a repair works on it."""
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")

    if node is None:
        pytest.skip("node is not installed here")

    app = _web("app.js")
    code = app[app.index("const tunGhosts = "): app.index("PAGES.tunnelsList = async")]
    driver = tmp_path / "gh.js"
    driver.write_text(
        code + "\nconst row = (id, name, type) => ({id, name, type, state: 'up', rtt_ms: 90, bw: {down: 300}, detail: {loss_pct: 0}});\n"
        "const cache = new Map(), res = {};\n"
        "res.first = tunGhosts([row(1, 'a', 'backhaul'), row(2, 'b', 'backhaul')], [], cache).length;\n"
        "res.gone = tunGhosts([row(1, 'a', 'backhaul')], [{name: 'b', mode: 'repair'}], cache);\n"
        "res.still = tunGhosts([row(1, 'a', 'backhaul')], [{name: 'b', mode: 'repair'}, {name: 'b', mode: 'repair'}], cache).length;\n"
        "res.never = tunGhosts([row(1, 'a', 'backhaul')], [{name: 'zzz', mode: 'repair'}], cache).length;\n"
        "res.back = tunGhosts([row(1, 'a', 'backhaul'), row(5, 'b', 'paqet')], [{name: 'b', mode: 'repair'}], cache).length;\n"
        "res.deleted = tunGhosts([row(1, 'a', 'backhaul')], [], cache).length + '/' + cache.has('b') + '/' + tunGhosts([row(1, 'a', 'backhaul')], [{name: 'b', mode: 'repair'}], cache).length;\n"
        "process.stdout.write(JSON.stringify(res));\n", encoding="utf-8")
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    res = json.loads(r.stdout)
    assert res["first"] == 0                                                                                   # nothing is gone: no placeholder
    g = res["gone"]
    assert len(g) == 1 and g[0]["name"] == "b" and g[0]["id"] < 0 and g[0]["state"] == "starting" and g[0]["type"] == "backhaul" and g[0]["bw"] is None and g[0]["ghost"] is True      # its old row, inert, in its old place
    assert res["still"] == 1 and res["never"] == 0                                                              # one placeholder however many times the repair is listed; a name never seen has none
    assert res["back"] == 0                                                                                    # the new row is there: the placeholder goes (the real row takes its own place)
    assert res["deleted"] == "0/false/0"                                                                       # a tunnel that is gone and not being repaired is forgotten for good (a later repair of that name finds no old row)
    page = app[app.index("PAGES.tunnelsList = async"): app.index("function tunGrid(t)")]
    assert "const all = list.concat(tunGhosts(" in page and "const rows = all.filter(" in page and "nProblems = all.filter(tunSev).length" in page and 'All <i class="cnt">${all.length}</i>' in page
    assert "[...rows].sort(tunCmp).map(row)" in page and "state.tunRowCache.get(t.name)" in app                                                                    # (a placeholder of a tunnel built again takes the place of the row it replaces; the order itself is tests/test_tunnel_order.py)


def test_a_standby_that_is_ready_and_idle_shows_no_bar():
    """The owner, 2026-10-19: "do not show it there - if the tunnel gets into trouble it switches by itself" (the handover is automatic in the modes fix and move)."""
    app = _web("app.js")
    fn = app.split("function tunStandby(t) {", 1)[1].split("const b = (label, click, pri, tip)", 1)[0]
    assert 'if (st === "ready" || st === "off") return "";' in fn                                                              # idle and ready: nothing drawn
    assert '"in_use" ? b("Back now"' in app and 'st === "off" ? b("Turn on"' in app                            # the bar stays for the other states: in use (Back now), off (Turn on), building, mended, failed


def test_a_suggestion_to_change_the_type_has_its_own_tag_and_button():
    app = _web("app.js")
    row = app.split("const sugRow = s =>", 1)[1].split("const sugBox =", 1)[0]
    assert 's.kind === "type" ? "speed"' in row and 's.kind === "type" ? `<button class="sm pri" onclick="apSugApply(' in row and "<span>Change type</span>" in row and "old type is put back" in row
    assert 'sugs.some(s => s.kind !== "type")' not in app and '.filter(s => s.kind !== "type")' in app                    # (2026-11-04: the note "it would do this by itself" is gone with the other extra sentences; a type is never suggested)


def test_the_tag_of_a_cut_tunnel_names_the_end_that_is_cut(tmp_path):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")

    if node is None:
        import pytest

        pytest.skip("node is not installed here")

    app = _web("app.js")
    code = app[app.index("const CUT_TAGS = ["): app.index("\n", app.index("const cutTag = t =>"))]
    driver = tmp_path / "tag.js"
    driver.write_text("const stText = t => t.state === 'up' ? 'ACTIVE' : t.state === 'down' ? 'DOWN' : 'UNKNOWN';\n" + code + "\nconst cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
                      "process.stdout.write(JSON.stringify(cases.map(c => cutTag(c))));\n", encoding="utf-8")
    cases = [("no answer from the foreign end over the GRE link", "foreign link"), ("the GRE interface pl-ir3 is DOWN on the Iran server", "Iran link"),
             ("Iran: nikatel-gre-pl-ir3.service is inactive", "Iran link"), ("foreign: nikatel-gre-pl-ir3.service is failed", "foreign link"),
             ("Iran: backhaul-iran-tcpmux-9906.service is inactive", "Iran service"), ("foreign: backhaul-kharej-tcpmux-9906.service is dead", "foreign service"),
             ("both servers do not answer (timeout)", "both servers down"), ("the Iran server does not answer (timeout after 35s)", "Iran server down"), ("the foreign server does not answer (x)", "foreign server down"), ("the Iran server is off or does not answer", "Iran server down"), ("the foreign server is off or does not answer", "foreign server down"), ("the Iran and foreign server is off or does not answer", "both servers down"),
             ("port 8072 answers on the server but not from ir9: blocked in front of the server", "port blocked"), ("port 8075 is not listening on the Iran server", "port closed"),
             ("port 8075 accepts connections but no data comes back through the tunnel", "no data"), ("no data moves through the tunnel under load: the last tests carried 0 Mb/s", "no data"),
             ("the link flaps: 5 of the last 10 checks failed, users see cuts", "flapping"), ("something odd happened here that is long", "down"), ("short odd", "short odd"), ("", "down")]
    r = subprocess.run([node, str(driver)], input=json.dumps([{"last_error": e, "state": "down"} for e, _ in cases]), capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    assert json.loads(r.stdout) == [want for _, want in cases]


def test_the_bandwidth_column_holds_the_capacity_and_what_the_users_use_and_the_traffic_column_is_gone():
    """The owner, 2026-10-17: "show the overall capacity and the bandwidth the users use; delete the traffic column; make the bandwidth column more useful and understandable; the numbers must be real, reliable and live"."""
    app, css = _web("app.js"), _web("lab.css")
    row = app.split("const row = t => {", 1)[1].split("const creating = false;", 1)[0]
    assert "<th>Traffic</th>" not in app and 'class="num hide-sm"' not in row and row.count("<td") == 8                       # the table is eight columns now: name, type, bandwidth, Iran, ping, foreign, ports, the end
    assert '<col style="width:13%"><col style="width:14%"><col style="width:10%"><col style="width:9%"><col style="width:11%"><col style="width:11%"><col style="width:8%"><col style="width:56px">' in app and app.count("<col ") >= 8      # (the owner, 2026-10-17: "the address cells are very crowded, too much empty space between the columns": every column but the last has a share of the width (the shares were tuned in a demo panel at 2000 / 1440 / 1180 px so the gaps between the columns come out about equal; the fluid layer spreads what they do not add up to), so no column piles up the room that is left)
    assert '"bandwidthmb s": 118' in _web("fluid.js")
    assert "const useOf = t =>" in app and "const bwUtil = t =>" in app and "const bwUse = t =>" in app and "const bwBar = t =>" in app and "const bwCap = t =>" in app and 'class="bwuse ${u.live ? "live" : "old"}"' in app
    assert "let tunLiveT = null;" in app and 'api("/api/tunnels/live")' in app and "setInterval(tunLiveTick, 4000)" in app and 'document.addEventListener("visibilitychange"' in app and "applyQ(); fxFit(); tunLiveStart();" not in app and "else { tunStrip(t.id); tunLiveStart(); }" in app and 'id="tun-bwbox-${t.id}">${tunBwBoxInner(t)}' in app
    assert "const liveAge = l => l.age + (Date.now() - (state.liveAt || Date.now())) / 1000;" in app                                # (the age comes from the server: no clock of the browser is compared with the server's)
    for sel in (".bwx {", ".bwr {", ".bwcap b {", ".bwsep {", ".bwuse {", ".bwbar {", "th.bwh .bwh-in em {"):
        assert "html body #page .tun-tbl " + sel in css, sel
    assert 'html[data-mode="light"] body #page .tun-tbl .bwsep {' in css


def test_the_bandwidth_row_is_one_number_each_and_the_breakdown_moved_into_the_tunnel_window():
    """The owner, 2026-10-17 (his picture: a PAQET row reading "199 ▼259 | ↓9.7 ↑3.8", both red): "what are these red numbers, not clear"; "instead of showing upload and download here, show one number"; "put more detail inside the tunnel box"."""
    app = _web("app.js")
    capcell = app.split("const bwCap = t => {", 1)[1].split("/* the numbers of what the users use change by themselves", 1)[0]
    usecell = app.split("const bwUse = t => {", 1)[1].split("const bwBar = t =>", 1)[0]
    assert "<em>" not in capcell and "▼" not in capcell and capcell.count("bwNum(capOf(t))") == 1                                 # the row: one capacity number, no second one beside it
    assert usecell.count("<i>↓</i>") == 1 and "↑" not in usecell and usecell.count("bwNum(u.down)") == 1 and "u.up" not in usecell      # the row: one usage number (the download), the upload is gone from here
    grid = app.split("function tunGrid(t) {", 1)[1].split("/* the \"times the tunnel was down\" box", 1)[0]
    big = app.split("const tunBwBoxInner = t => {", 1)[1].split("const capTip", 1)[0]
    assert "const tunUseHtml" not in app and "<small>In use now</small><b>↓ " in big and "<em>↑ ${bwNum(u.up)}</em>" in big and "<small>Capacity</small>" in big and "tunBwBoxInner(t)" in grid      # the tunnel window still has both numbers, with the share of the capacity they use (the big meter of the Bandwidth row)
    assert 'ago(b.at) + " ago"' in grid and "bwWhy(t)" in big and "bwMeasure(" in grid              # ... and the capacity, its usual level, when it was last measured; the sentence about a drop is the Bandwidth row's (only when the users feel it)


def test_the_numbers_of_the_bandwidth_cell_are_formatted_and_judged_the_way_the_owner_reads_them(tmp_path):
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")

    if node is None:
        pytest.skip("node is not installed here")

    app = _web("app.js")
    code = (app[app.index("const bwFmt = v =>"): app.index("\n", app.index("const bwFmt = v =>"))] + "\n" + app[app.index("const BW_STALL = "): app.index("\n", app.index("const BW_STALL = "))] + "\n"
            + app[app.index("const bwNum = v =>"): app.index("/* the numbers of what the users use change by themselves")])
    driver = tmp_path / "bw.js"
    driver.write_text(
        "const esc = s => String(s == null ? '' : s); const mbps = v => v == null ? '-' : v.toFixed(1) + ' Mb/s'; const ago = () => '1m'; const bwPending = () => false; const bwTip = () => 'tip';\n"
        "const state = {live: {}, liveAt: Date.now()};\n" + code + "\n"
        "const now = Date.now() / 1000; const mk = (bw, rx, tx) => ({id: 7, state: 'up', bw, rx_mbps: rx, tx_mbps: tx, last_check_at: now - 30});\n"
        "const live = (down, up, age) => { state.live = {7: {down, up, age}}; state.liveAt = Date.now(); };\n"
        "const res = {};\n"
        "res.nums = [bwNum(87.34), bwNum(8.4), bwNum(0.4), bwNum(0.02), bwNum(1234), bwNum(15000), bwNum(999.6), bwFmt(1234), bwFmt(null)];\n"
        "let t = mk({down: 312, state: 'ok'}, 5, 1); live(87, 12, 3);\n"
        "res.live = {use: bwUse(t), bar: bwBar(t), util: bwUtil(t)};\n"
        "live(250, 20, 3); res.hot = bwBar(t); live(300, 20, 3); res.full = bwBar(t); live(400, 20, 3); res.over = bwBar(t); live(1500, 20, 3); res.mixed = bwUse(t);\n"
        "state.live = {}; res.cycle = bwUse(t);\n"
        "t = mk({down: 312, state: 'ok'}, null, null); t.last_check_at = 0; res.none = {use: bwUse(t), bar: bwBar(t), util: bwUtil(t)};\n"
        "live(87, 12, 200); res.stale = bwUse(mk({down: 312}, 40, 4));\n"
        "res.cap = {big: bwCap(mk({down: 1234, state: 'ok'})), drop: bwCap(mk({down: 90, state: 'drop', ref: 310, drop: {from: 310}})), stall: bwCap(mk({down: 0, state: 'drop', ref: 300})), low: bwCap(mk({down: 230, state: 'low', ref: 300})), none: bwCap(mk({})),\n"
        "  slow: bwCap(mk({down: 0.8, state: 'slow'})), young: bwCap(mk({down: 0.8, state: 'learning'})), under: bwCap(mk({down: 0.4, state: 'drop'})), over: bwCap(mk({down: 0.6, state: 'drop', ref: 100, drop: {from: 100}}))};\n"
        "state.use24 = {7: {peak: 13.0, avg: 5.2}}; res.day = {slow: bwCap(mk({down: 0.4, state: 'slow'})), small: bwCap(mk({down: 300, state: 'ok'})), util: bwUtil(mk({down: 0.4, state: 'slow'}), 0)};\n"
        "process.stdout.write(JSON.stringify(res));\n", encoding="utf-8")
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    res = json.loads(r.stdout)
    assert '<b>13</b>' in res["day"]["slow"] and 'class="bwcap slow"' in res["day"]["slow"] and '<b>300</b>' in res["day"]["small"]      # 1.69.21: the users carried 13 in the last 24 hours, the little test said 0.4: the row says 13 (at least what the users got); a test above the peak says itself
    assert res["nums"] == ["87", "8.4", "0.40", "0", "1234", "15000", "1000", "1234 Mb/s", "—"]      # always Mb/s, never Gb/s (the owner, 2026-10-17: "do not write Gig, everything in Mb")
    assert 'class="bwuse live"' in res["live"]["use"] and "<b>87</b>" in res["live"]["use"] and "<b>12</b>" not in res["live"]["use"]      # one number - the download; the upload stays in the tooltip and the tunnel window
    seen = re.sub(r'title="[^"]*"', "", res["live"]["use"])                                                                  # (what is SEEN: the tooltip keeps its units)
    assert "Mb/s" not in seen and "Gb/s" not in seen and "<small>" not in seen                                               # and no unit beside the numbers: it is in the header of the column
    assert res["live"]["util"] == pytest.approx(87 / 312) and 'class="bwbar"' in res["live"]["bar"] and "width:28%" in res["live"]["bar"]      # the bar is the part of the capacity the users use
    assert 'class="bwbar"' in res["hot"] and 'class="bwbar"' in res["full"] and 'class="bwbar"' in res["over"] and "width:100%" in res["over"]      # one colour at any load (the owner, 2026-10-19: the number of the users and its bar never change colour), never wider than the box
    assert "<b>1500</b>" in res["mixed"] and "<b>20</b>" not in res["mixed"] and "Gb" not in res["mixed"]                                                     # a download of 1.5 Gb/s is 1500, in Mb (the upload, 20, is not in the row)
    assert 'class="bwuse old"' in res["cycle"] and "<b>5.0</b>" in res["cycle"] and "<b>1.0</b>" not in res["cycle"]                                          # without a live number: the last check's download, marked as not live
    assert 'class="bwuse none"' in res["none"]["use"] and "—" in res["none"]["use"] and res["none"]["util"] is None and "width:0%" in res["none"]["bar"]    # no counter: a dash and an empty bar, never a made-up zero
    assert 'class="bwuse old"' in res["stale"] and "<b>40</b>" in res["stale"]                                                                               # a live number older than two minutes is not shown
    assert "<b>1234</b>" in res["cap"]["big"] and "Gb" not in res["cap"]["big"] and "<small>" not in res["cap"]["big"] and 'class="bwcap drop"' in res["cap"]["drop"] and "<b>90</b>" in res["cap"]["drop"] and "<em>" not in res["cap"]["drop"] and "▼" not in res["cap"]["drop"]      # the row shows only the number it dropped TO (90), red; the usual level (310) is the tooltip and the tunnel window (the owner, 2026-10-17: two red numbers were not clear)
    assert "<b>0</b>" in res["cap"]["stall"] and 'class="bwcap drop"' in res["cap"]["stall"] and "<em>" not in res["cap"]["stall"] and 'class="bwcap none"' in res["cap"]["none"] and "—" in res["cap"]["none"]
    assert 'class="bwcap ok"' in res["cap"]["low"] and "<b>230</b>" in res["cap"]["low"] and "low" not in re.sub(r'title="[^"]*"', "", res["cap"]["low"])      # a capacity a little under the usual (60-80 %) is not coloured: only a real drop or a stall is (the owner, 2026-10-17: "do not show these yellow numbers unless there is really a problem")
    # 1.69.14, the owner's own numbers: 0.6 and 0.8 Mb/s were RED on the page while the Doctor saw no drop. Red is the Doctor's verdict (a drop, or a test under 0.5 that moved nothing); a very slow tunnel the Doctor confirmed is amber
    assert 'class="bwcap slow"' in res["cap"]["slow"] and "<b>0.80</b>" in res["cap"]["slow"] and 'class="bwcap ok"' in res["cap"]["young"] and "<b>0.80</b>" in res["cap"]["young"]       # (a number the Doctor has not judged yet is not painted)
    assert 'class="bwcap drop"' in res["cap"]["under"] and 'class="bwcap drop"' in res["cap"]["over"]                                                                                         # (a drop is red whatever its number)


def test_the_ping_cell_has_the_ping_above_an_arrow_at_each_end_of_a_dotted_line_and_the_loss_below():
    """The owner, 2026-10-17: "fix this arrow and the way the ping and the packet loss are placed" (his picture: 78 ms, then <- . . . ->, then 0 %; a cut link is red with a cross and says nothing)."""
    app, css = _web("app.js"), _web("lab.css")
    cell = app.split("const pingCell = t => {", 1)[1].split("const row = t => {", 1)[0]
    assert cell.index('<b class="ms') < cell.index('<i class="wire">') < cell.index('<small class="loss')              # ping, wire, loss: top to bottom
    assert '${ARR_L}<u class="dots"></u>${ARR_R}' in cell and "tl-top" not in cell and 'class="pk' not in cell and '<td class="td-arrow">${pingCell(t)}</td>' in app
    assert '${cut ? "" : t.rtt_ms != null' in cell and '${cut ? "" : l.v != null' in cell                                # a cut link says nothing above or below
    for sel in (".tlink {", ".tlink.down, html body #page .tun-tbl .tlink.cut {", ".tlink .ah {", ".tlink .dots {", ".tlink .dots::before {", ".tlink .xx {", ".tlink .loss.hi {"):
        assert "html body #page .tun-tbl " + sel in css, sel
    assert "@keyframes tlFlow" in css and 'html[data-anim="rich"] body #page .tun-tbl .tlink.up .dots::before' in css          # (the dots flow only when the owner chose rich animations)
    assert "th.bwh .bwh-in em {" in css and "th.bwh small" not in css and "@container (max-width: 206px)" not in css                # (the header is the word and the unit; the legend of the old header and its container query are gone)


def test_the_end_of_a_tunnel_row_is_the_dots_button_of_the_server_list_and_the_soft_arrow_is_gone():
    """The owner, 2026-10-17 (his picture of the "›" at the end of a row): "turn these arrows into three stacked dots, so that when you click it brings the options, like the server section"."""
    app, css, lab, appcss = _web("app.js"), _web("lab.css"), _web("lab.js"), _web("app.css")
    row = app.split("const row = t => {", 1)[1].split("const creating = false;", 1)[0]
    assert '<td class="tun-act"><div class="td-act">' in row and 'labKebab("tun", t.id, "Actions of " + t.name)' in row and row.count("<td") == 8
    assert 'typeof labKebab === "function"' in row and 'class="busy-chip" title="the tunnel is being rebuilt"' in row                      # (a tunnel that is being rebuilt shows its spinner in place of the button)
    assert '<col style="width:8%"><col style="width:56px"></colgroup>' in app                                                            # (the last column is as wide as the button needs)
    assert ".tun-tbl td:last-child::after { content:" not in appcss and "padding-right: 52px" not in appcss.split(".tun-tbl td:last-child {", 1)[1].split("}", 1)[0]      # (the tunnel's own arrow and the room kept for it are gone ...)
    assert "html body #page .tun-tbl td:last-child::after { content: none !important; }" in css                                             # ... and the "›" every clickable row shows on hover (app.css) is switched off here, as in the server list (lab.css)
    assert "function tunMenuItems(id)" in lab and 'if (ctx === "tun") return tunMenuItems(id);' in lab and "const labKebab = (ctx, id, label) =>" in lab      # (the menu is the one of the tunnel window)
    assert "html body #page .tun-tbl .tun-act .lab-kb {" in css and "html body #page .tun-tbl td.tun-act {" in css


def test_the_copy_mark_of_an_address_sits_inside_the_address_box_so_a_cell_cannot_cut_it():
    """The owner, 2026-10-17: "the copy icon falls incomplete". The mark hung outside the address, in 8 px of cell padding, and the cell cut it; now the box grows by the mark when the pointer is on it."""
    css = _web("lab.css")

    for sel in (".td-node .ip-copy {", ".td-node .ip-copy::before {", ".td-node.ir .ip-copy::before {", ".td-node .ip-copy:hover {", ".td-node.ir .ip-copy:hover {", ".td-node .ip-copy:hover::before {"):
        assert "html body #page .tun-tbl " + sel in css, sel

    box = css.split("html body #page .tun-tbl .td-node .ip-copy {", 1)[1].split("}", 1)[0]
    assert "display: inline-block" in box and "max-width: 100%" in box and "overflow: hidden" in box and "text-overflow: ellipsis" in box     # (never wider than the cell: a tight cell cuts the address with "...", not the mark)
    assert "padding-right: 18px" in css and "padding-left: 18px" in css and 'html[data-mode="light"] body #page .tun-tbl .td-node .ip-copy::before' in css


def test_the_address_cells_of_the_tunnel_table_breathe_and_the_columns_share_the_width():
    """The owner, 2026-10-17 (his picture of the tunnels table): "the parts where the server addresses are written are very crowded; the empty space between the columns is too much; put the columns right"."""
    css = _web("lab.css")
    block = css.split("/* 1.64.6 - the columns of the tunnel table share the width", 1)[1].split("/* 1.64.0 - the second row of boxes", 1)[0]
    assert "html body #page .tun-tbl td.td-node.ir { padding-right: 20px; }" in block and "html body #page .tun-tbl td.td-node:not(.ir) { padding-left: 20px; }" in block      # air between an address and the ping arrows
    assert "html body #page .tun-tbl td.td-node .ip-copy { margin-top: 3px; font-size: 11.5px; font-weight: 400;" in block                                                       # the address is lighter than the name above it
    assert 'html:not([data-mode="light"]) body #page .tun-tbl td.td-node .ip-copy { color: #97a5c3; }' in block and "td.td-node b { font-weight: 700; }" in block


def test_the_tunnel_window_is_one_summary_table_and_the_list_stays_calm():
    """The owner, 2026-10-17: "show the stability and the quality of the users' internet ... I do not want the cards to be crowded"; 2026-11-03 (his picture of the window with its nine boxes): "instead of all these windows, one nice table with
    the information written in summary"; 2026-11-04 (his picture of the window, a scroll bar at its side): "squeeze these so that nobody has to scroll". The banners stay on top; ONE table of seven rows, several facts to a row."""
    app, css = _web("app.js"), _web("lab.css")
    body = app.split("function tunWinHtml(t) {", 1)[1].split("function tunBanner", 1)[0]
    assert "tunBanner(t) + tunStandby(t) + tunTrident(t) + tunLane(t) + tunGrid(t);" in body and 'class="sgrid"' not in body
    grid = app.split("function tunGrid(t) {", 1)[1].split("/* the \"times the tunnel was down\" box", 1)[0]
    assert '<table class="tsum">' in grid and grid.count("<table") == 1 and 'class="sbox' not in grid and 'class="kv2"' not in grid
    assert "grp(" not in grid and "<tr class=\"g\">" not in grid          # (no heading rows: they cost three rows of height)
    for k in ('tile("Ping"', 'tile("Loss"', 'tile("Quality"', 'tile("Users"', 'head("Bandwidth <small>Mb/s</small>"', 'end("Iran", t.iran_name, t.iran_host)', 'end("Foreign", t.foreign_name, t.foreign_host)', "<small>Ports</small>"):          # (2026-12-28: four numbers, two cards, the two ends)
        assert k in grid, k
    assert 'row("Users", tunUsersCell(t))' in grid and "${wrong ? `<div class=" in grid          # (the table is there only for what is wrong)
    users = app.split("const tunUsersCell = t => {", 1)[1].split("const UP_WORD", 1)[0]
    assert "Tie the configs to their tunnels in the Doctor page" in users and "-webkit-line-clamp: 2" in css      # (the sentence of the Doctor is the tip of the grade; a long sentence under a row is two lines at most)
    assert '["Answered", "Cuts", "Last cut"]' in grid and 'class="lab-ups" id="tun-ov-${t.id}"' in grid and 'id="tun-st-${i}-${t.id}"' in grid and 'id="tun-ov-pct-${t.id}"' in grid
    assert "api(`/api/tunnels/${id}/stability`)" in app and "/checks?hours=24" not in app.split("async function tunStrip(id) {", 1)[1].split("\n}\n", 1)[0]
    row = app.split("const row = t => {", 1)[1].split("const creating = false;", 1)[0]
    assert "t.ux" not in row and "stability" not in row.lower()                                           # (the rows of the list carry neither: they are in the window)
    for sel in ("table.tsum {", ".tsum th {", ".tsum td {", ".tsum .us-line {", ".tw .lab-ups {", ".tw-tiles {", ".tw-ends {"):
        assert "html body #modal .tunwin " + sel in css, sel
    assert '.tunwin .sbox[data-b="users"]' not in css and '.tunwin .sbox[data-b="stability"]' not in css


def test_the_users_row_counts_what_the_doctor_keeps_of_the_configs_that_ride_the_tunnel(tmp_path):
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")

    if node is None:
        pytest.skip("node is not installed here")

    app = _web("app.js")
    code = app[app.index("const UX_WORD ="): app.index("const UP_WORD =")]
    driver = tmp_path / "ux.js"
    driver.write_text(
        "const esc = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;'); const ago = () => '5m'; const SI = {users: '<svg></svg>'};\n" + code + "\n"
        "const bad = [{config: 'a', issue: 'down', text: 'does not connect'}, {config: 'b', issue: 'slow_ping', text: 'ping 900 ms'}, {config: 'c', issue: 'slow_speed', text: 'speed 3 Mb/s'}, {config: 'd', issue: 'unstable', text: 'half of its tests'}];\n"
        "const res = {good: tunUsersCell({ux: {grade: 'good', known: 4, bad: [], at: 1}}), poor: tunUsersCell({ux: {grade: 'poor', known: 5, at: 1, bad, why: {text: 'The tunnel is healthy but the problem is BEYOND it.'}}}),\n"
        "  fair: tunUsersCell({ux: {grade: 'fair', known: 6, at: 1, bad: bad.slice(0, 1), why: {text: 'not shown for fair'}}}), none: tunUsersCell({}), unk: tunUsersCell({ux: {grade: 'unknown', known: 0, bad: []}})};\n"
        "process.stdout.write(JSON.stringify(res));\n", encoding="utf-8")
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    res = json.loads(r.stdout)
    assert '<b class="gw-ok">Good</b> <small class="mut">4 of 4 configs fine · 5m ago</small>' in res["good"] and 'class="us-line"' not in res["good"]
    assert '<b class="err" title="The tunnel is healthy but the problem is BEYOND it.">Poor</b>' in res["poor"] and "1 of 5 configs fine" in res["poor"] and "2 slow · 1 unstable · 1 down" in res["poor"]
    assert res["poor"].count('<span class="us-line" title=') == 2 and "+2 more" in res["poor"]      # two problems in a few words each, the rest counted, the Doctor's sentence is the tip of the grade
    assert '<b class="warn">Fair</b>' in res["fair"] and "5 of 6 configs fine" in res["fair"] and "not shown for fair" not in res["fair"]            # (the Doctor's sentence is for a poor or bad grade)
    for k in ("none", "unk"):
        assert "not known yet" in res[k] and "Tie the configs to their tunnels in the Doctor page" in res[k] and 'class="us-line"' not in res[k]      # no config rides it: it says so, never a made-up grade


def test_a_server_has_a_spoof_test_in_its_tests_menu_and_the_picker_names_both_spoofing_carriers():
    """The owner, 2026-10-17: "this is the way to tell whether a server eats spoofs - add it to the Servers section"; "SNI spoofing is not there at all - fix its name or its description"."""
    app, lab, css = _web("app.js"), _web("lab.js"), _web("lab.css")
    assert "body #ask .ask-box .ask-act.ask-choices button { height: auto; min-height: 40px;" in css and "body #ask .ask-box .ask-act.ask-choices button small { display: block;" in css      # (the second line of a choice - the address of a server - is not cut: his picture of the dialog)
    assert 'labIt("Spoof test…", "spoof", () => srvSpoof(s.id, nm))' in lab and "window.srvSpoof = async (id, name) =>" in lab and "`/api/servers/${id}/spoof-test`" in lab and "spoof_ip: ip.trim()" in lab
    assert "  spoof: '<path d=" in lab and 'glassChoice(`Spoof test of ${name}' not in lab and "10.10.10.10" in lab                       # (the icon, the target of the forged packets, the address to forge)
    assert "const spfTxt = p =>" in app and 'row("Spoofing", "spf", x.spoof ? spfTxt(x.spoof)' in app
    assert '"backpack_direct:sni": "fake TLS hello: only a domain passes (root)"' in app and '"backpack_direct:spoof": "forged source address (root)"' in app and "Fake SNI <small>(the domain the fake TLS hello names" in app
    assert 'name="spoof_profile"' in app and 'name="spoof_src_ip"' in app and 'name="spoof_interface"' in app and '"spoof_profile", "spoof_src_ip", "spoof_interface"' in app and "const SPOOF_PROFILES = [[" in app
    assert "BackPack Direct · IP spoofing" in app and "BackPack Direct · PCK / SNI spoofing" in app and "FAKE TLS hello" in app


def test_the_spoof_test_never_opens_a_list_the_system_picks_the_target(tmp_path):
    """The owner, 2026-10-17: "instead of this list, use a server that already tested OK"; 2026-10-19 (his picture: a list of Iran servers for an Iran server): "I do not want a list at all - the system checks which server can be the target"
    (the panel picks it: services/nodes.py spoof_auto - a server of the other kind, a proven listener first, the next one when a target cannot be used)."""
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed here")

    lab = _web("lab.js")
    start = lab.index("window.srvSpoof = async (id, name) => {")
    code = lab[start: lab.index("\nlet labFollowT", start)]
    driver = tmp_path / "spoof.js"
    driver.write_text(
        "const window = {};\n"
        "const state = {serversCache: []};\n"
        "let apiCalls = [], toasts = [];\n"
        "const gprompt = async () => '10.10.10.10';\n"
        "const api = async (url, opts) => { apiCalls.push({url, body: JSON.parse((opts || {}).body || '{}')}); return {can: true, level: 'yes', verdict: 'ok', target: 'fo01'}; };\n"
        "const toast = m => toasts.push(m); const refresh = () => {};\n"
        + code + "\n"
        "(async () => {\n"
        "  await window.srvSpoof(1, 'ir01');\n"
        "  process.stdout.write(JSON.stringify({apiCalls, toasts}));\n"
        "})();\n",
        encoding="utf-8",
    )
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    res = json.loads(r.stdout)
    assert res["apiCalls"] == [{"url": "/api/servers/1/spoof-test", "body": {"spoof_ip": "10.10.10.10"}}]      # no target is named: the panel picks it
    assert any("(target: fo01)" in m for m in res["toasts"])                                                         # ... and says which one it used

def test_the_password_box_of_the_sign_in_page_keeps_the_colour_of_the_field_when_the_browser_fills_it():
    """The owner, 2026-10-17 (his picture: a white box with the dots of the password hardly visible): a saved password painted the box light blue and the light dots could not be read on it."""
    css = _web("login.css")

    for st in (":-webkit-autofill", ":-webkit-autofill:hover", ":-webkit-autofill:focus", ":-webkit-autofill:active"):
        assert "html body .lg-in input:not([type=checkbox])" + st in css, st

    assert "-webkit-box-shadow: 0 0 0 1000px var(--uk-field) inset !important;" in css and "-webkit-text-fill-color: var(--uk-text) !important;" in css
    assert 'html[data-mode="light"] body .lg-in input:not([type=checkbox]):-webkit-autofill' in css and "0 0 0 1000px #f4f7fd inset !important" in css


def test_the_doctor_page_has_a_knowledge_tab_for_what_it_knows_and_remembers():
    app, kn, index, main = _web("app.js"), _web("knowledge.js"), _web("index.html"), (Path(__file__).resolve().parent.parent / "nikatel" / "main.py").read_text(encoding="utf-8")
    assert 'tabBtn("know", "spark", "Knowledge"' in app and 'id="ap-t-know"' in app and 'id="kn-box"' in app and '["now", "done", "moves", "ana", "know", "rev"]' in app and 'if (k === "know") knLoad();' in app and 'if (apTab === "know") knLoad();' in app
    assert '<script src="/static/knowledge.js"></script>' in index and '"knowledge.js"' in main
    assert 'api("/api/doctor/knowledge")' in kn and '/api/doctor/knowledge/survey' in kn and '/api/doctor/knowledge/stop' in kn and 'window.knSet = async body =>' in kn and "What the Doctor remembers of cuts" in kn
    assert all(f'"{k}"' in app.split("const AP_LABEL = {", 1)[1].split("};", 1)[0] or f'{k}:' in app.split("const AP_LABEL = {", 1)[1].split("};", 1)[0] for k in ("bp:wss", "bp:ws", "bp:wsmux", "bp:kcp", "bp:quic", "bp:pck", "bp:xdi", "bpd:quic", "bpd:pck", "bpd:xdi", "tcpmux", "paqet", "chisel:fwd"))


def test_the_pasarguard_card_has_two_safe_buttons_and_no_list():
    """The owner, 2026-10-18: "an option for the update of the panel and one for only the nodes"; 2026-10-31: the Panels / Nodes box "removed entirely", and "instead of 3 buttons the two buttons that are Safe update - and
    when there is no update their buttons are off"."""
    upd, css = _web("pg_update.js"), _web("lab.css")
    assert 'const go = `<div class="pgu-go">${btn("panel", "Safe update panel…", panelLeft,' in upd and '${btn("nodes", "Safe update nodes…", nodesLeft,' in upd and "return hero + go + autoRow;" in upd      # (autoRow: the nightly switch under the two buttons, 2026-11-03)
    assert 'class="pgu-list"' not in upd and "window.pgUpdAll" not in upd and "const prow = " not in upd and "const nrow = " not in upd and "pgUpdPanelTop" not in upd and "pgUpdNodesOnly" not in upd and "pgu-safe" not in upd
    assert "const panelLeft = panels.some(p => p.behind === true), nodesLeft = swN.length > 0 || xrN.length > 0;" in upd and '${left && !ro ? "" : "disabled"}' in upd and '"Nothing to update: "' in upd      # (off when there is nothing to update, and when the panel is read-only)
    assert "window.pgUpdSafe = async scope =>" in upd and "api(`/api/pg-updates/safe/plan?scope=${scope}`)" in upd and 'JSON.stringify({scope, typed:' in upd and "window.pgUpdAddHost = pid =>" in upd and "pgUpdAddHost(${p.id})" in upd
    assert "html body #page .abt-pg .pgu-go { display: grid; grid-template-columns: 1fr 1fr;" in css
    assert "html body #page .abt-pg .pgu-go { display: grid; grid-template-columns: 1fr 1fr;" in css and "html body #page .abt-pg .pgu-go button {" in css and "height: 28px !important;" in css


def test_the_tags_of_the_problems_column_are_small_pale_and_bright_under_the_pointer():
    """The owner, 2026-10-18: "the colour of the tags paler, brighter when I go over the card, and the tags smaller"."""
    css = _web("lab.css")
    assert "html body #page .lab-tbl td.lab-pb .lab-iss { height: 14px; max-width: 100%; margin: 2px 3px 2px 0; padding: 0 5px; gap: 3px; border-radius: 7px; font-size: 9px; opacity: .58;" in css
    assert "html body #page .lab-tbl td.lab-pb { white-space: normal; text-overflow: clip; line-height: 1;" in css and ".srv-tbl td { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }" in _web("app.css")       # (no room for all the tags: they go on a second line inside the card - the list's own rule for every cell was one line, cut with an ellipsis)
    assert "html body #page .lab-tbl td.lab-pb .lab-iss svg { width: 8px; height: 8px; }" in css and "html body #page .lab-tbl tr:hover td.lab-pb .lab-iss { opacity: 1; }" in css
    assert "@media (hover: none) { html body #page .lab-tbl td.lab-pb .lab-iss { opacity: .85; } }" in css            # (a phone has no pointer to brighten them)
    assert ".lab-tbl td.lab-pb .lab-iss.bad { color: #ff8a9b;" in css                                                # (the colours themselves are the old ones: the opacity makes them paler in both modes)


def test_the_facts_of_the_service_share_the_strip_between_their_dividers():
    """The owner, 2026-10-18: "fix the spacing of these too" (Works by · Mode · Tunnel checks · Server checks · Session · Copy diagnostics)."""
    css = _web("lab.css")
    assert "html body #page .abt-foot { justify-content: flex-start; gap: 0; padding: 8px 12px; }" in css
    assert "html body #page .abt-foot > span, html body #page .abt-foot > span:nth-last-child(2) { flex: 1 0 auto; min-width: auto; justify-content: center; gap: 9px; padding: 0 18px; }" in css
    assert "html body #page .abt-foot > button.abt-diag { flex: none; margin: 0 0 0 12px; }" in css


def test_every_section_has_its_own_address_and_it_costs_the_panel_nothing(tmp_path):
    """The owner, 2026-10-18: "each section should have its own address - unless it makes the panel slow". The router is run for real under node with the pieces of the page stubbed."""
    import json
    import shutil
    import subprocess

    import pytest

    app = _web("app.js")
    assert "async function refreshNow() {\n  routeWrite();" in app and "Promise.resolve().then(() => { if (!routeApply(true)) go(state.page); });" in app      # (one string compare per draw; the address is read before the first page is chosen)
    assert 'window.addEventListener("popstate", routeBack); window.addEventListener("hashchange", routeBack);' in app and "const routeBack = () => { if (routeApply()) return; routeWrite.fix = true;" in app
    assert "api(" not in app[app.index("function routeOf()"): app.index("window.addEventListener(\"popstate\"")]      # (the router asks the server for nothing)
    node = shutil.which("node")

    if node is None:
        pytest.skip("node is not installed here")

    code = app[app.index("function routeOf()"): app.index('window.addEventListener("popstate"')]
    driver = tmp_path / "route.js"
    driver.write_text(
        "const SUB = {tunnels: [['list', 'a'], ['repairs', 'b'], ['dns', 'c'], ['gateway', 'd', '', 'off']], nodes: [['lab', 'a'], ['add', 'b', '', 'act']], pgpanel: [['settings', 'a'], ['users', 'b']]};\n"
        "const SET_TABS = {account: 1, backup: 1, ai: 1, bot: 1, look: 1, update: 1}, SET_OFF = new Set(['bot']), NAV_ALIAS = {servers: 'nodes', actions: 'tunnels/repairs'}, PAGES = {dashboard: 1, nodes: 1, tunnels: 1, pgpanel: 1, settings: 1, bot: 1}, SHOPBOT_UI = false, LITE = false, LITE_OFF = new Set();\n"
        "const state = {page: 'dashboard', stab: 'account', sub: {}}; const sub = p => state.sub[p] || (SUB[p] || [])[0][0];\n"
        "const loc = {hash: ''}; global.location = loc; const hist = []; global.history = {pushState: (a, b, h) => { hist.push(['push', h]); loc.hash = h; }, replaceState: (a, b, h) => { hist.push(['replace', h]); loc.hash = h; }};\n"
        "const went = []; const go = (page, tab) => { went.push([page, tab]); const t = NAV_ALIAS[page] ? NAV_ALIAS[page].split('/') : [page, tab]; state.page = t[0]; if (t[0] === 'settings') { if (tab) state.stab = tab; } else if (tab || t[1]) state.sub[t[0]] = tab || t[1]; routeWrite(); };\n"
        + code + "\n"
        "const res = {}; const at = h => { loc.hash = h; went.length = 0; hist.length = 0; const r = routeApply(); return {r, went: went.slice(), hist: hist.slice(), now: routeOf()}; };\n"
        "res.first = (() => { state.page = 'dashboard'; loc.hash = ''; routeWrite(); return hist.slice(); })();\n"
        "res.tab = at('#/tunnels/repairs'); res.settings = at('#/settings/update'); res.pgpanel = at('#/pgpanel/users');\n"
        "res.badtab = at('#/tunnels/nothing'); res.off = at('#/tunnels/gateway'); res.act = at('#/nodes/add'); res.offsettings = at('#/settings/bot');\n"
        "res.alias = at('#/servers'); res.alias2 = at('#/actions'); res.nopage = at('#/nowhere/x'); res.junk = at('#hello'); res.bot = at('#/bot');\n"
        "res.again = (() => { state.page = 'tunnels'; state.sub.tunnels = 'dns'; loc.hash = '#/tunnels/dns'; went.length = 0; const r = routeApply(); return {r, went: went.slice()}; })();\n"
        "res.push = (() => { state.page = 'tunnels'; state.sub.tunnels = 'list'; loc.hash = '#/tunnels/dns'; hist.length = 0; routeWrite(); return hist.slice(); })();\n"
        "res.boot = (() => { state.page = 'tunnels'; state.sub.tunnels = 'dns'; loc.hash = '#/tunnels/dns'; went.length = 0; const r = routeApply(true); return {r, went: went.slice()}; })();\n"
        "res.junkfix = (() => { state.page = 'tunnels'; state.sub.tunnels = 'dns'; loc.hash = '#/nowhere'; hist.length = 0; routeBack(); return hist.slice(); })();\n"
        "res.opened = (() => { routeWrite.seen = false; state.page = 'tunnels'; state.sub.tunnels = 'repairs'; loc.hash = '#/tunnels/repairs'; hist.length = 0; routeWrite(); const a = hist.slice(); state.page = 'settings'; state.stab = 'update'; routeWrite(); return [a, hist.slice()]; })();\n"
        "process.stdout.write(JSON.stringify(res));\n", encoding="utf-8")
    r = subprocess.run([node, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    res = json.loads(r.stdout)
    assert res["junkfix"] == [["replace", "#/tunnels/dns"]]                                                              # an address that names no page is put right in place (no step added to the history)
    assert res["boot"]["r"] is True and res["boot"]["went"] == [["tunnels", "dns"]]                                       # the panel opened on the address of the page that was open last: the page is still set up (title, tab bar, draw) - only the pop of an address the page wrote itself is skipped
    assert res["opened"] == [[], [["push", "#/settings/update"]]]                                                        # a page opened ON an address writes nothing, and the first click after it is a new step (it must not replace the page that was opened: the back button would skip it)
    assert res["first"] == [["replace", "#/dashboard"]]                                                                 # the first address replaces the empty one: no extra step in the history
    assert res["tab"]["r"] and res["tab"]["went"] == [["tunnels", "repairs"]] and res["tab"]["now"] == "#/tunnels/repairs"
    assert res["settings"]["went"] == [["settings", "update"]] and res["settings"]["now"] == "#/settings/update"
    assert res["pgpanel"]["went"] == [["pgpanel", "users"]]
    assert res["badtab"]["went"] == [["tunnels", None]] and res["badtab"]["hist"][-1][0] == "replace"                  # a tab that does not exist: the page opens, the address is corrected in place
    assert res["off"]["went"] == [["tunnels", None]] and res["act"]["went"] == [["nodes", None]] and res["offsettings"]["went"] == [["settings", None]]      # a tab that is switched off, a door to an action, a closed tab of Settings: never opened by an address
    assert res["alias"]["went"] == [["servers", None]] and res["alias2"]["went"] == [["actions", None]]                  # an old page name goes through the page's own alias
    assert res["nopage"]["r"] is False and res["junk"]["r"] is False and res["bot"]["r"] is False and res["nopage"]["went"] == []      # an address that names no page (or the Shop bot, which is off) opens what was open last
    assert res["again"]["r"] is True and res["again"]["went"] == []                                                      # the pop of an address the page wrote itself changes nothing
    assert res["push"] == [["push", "#/tunnels/list"]]                                                                   # a click on a tab is a new step of the history: the back button goes back


def test_the_sign_in_page_and_the_pasarguard_box_follow_the_ui_kit_sheet():
    """The owner, 2026-10-18: "make the sign-in page exactly like the MacBook" (the sheet docs/design/ui-kit-components.webp) and the same for the PasarGuard update: the primary button is the sheet's flat "Connect" (no gloss),
    the field has its icon inside and a bright blue ring."""
    css = _web("lab.css")
    block = css[css.index("/* 1.69.8 - the sign-in page"):]
    assert (Path(__file__).resolve().parent.parent / "docs" / "design" / "ui-kit-components.webp").exists()
    assert "html body .login button.pri::before, html body .login button.pri::after, html body #page .sf .abt-pg button.pri:not(.eye)::before, html body #page .sf .abt-pg button.pri:not(.eye)::after { content: none !important; display: none !important; }" in block      # (no gloss pill)
    assert "background-image: linear-gradient(180deg, #1a73ff, #0b5cf0) !important;" in block and "html body #page .sf .abt-pg button.pri:not(.eye) {" in block      # (the Settings frame's own quiet tint of a primary button is beaten by its own specificity: .sf .abt-pg ... :not(.eye))
    assert "button.pri:not(:disabled):hover" in block and "linear-gradient(180deg, #40609d, #2e4b82)" in block and "button.pri:not(:disabled):active" in block      # (the sheet: steel blue under the pointer, dark when pressed)
    assert "html body .login .lg-in .lg-ic { width: 42px; background: transparent; border-inline-end: 0;" in block and "html body .login .lg-in:focus-within { border-color: #2f7bff;" in block      # (the icon is INSIDE the field; login.css loads after lab.css, so the rules name .login)
    assert "html body #page .sf button.pri:not(.eye) { background: rgba(122,176,255,.14) !important;" in _web("app.css")      # (what the PasarGuard box had: the quiet tint of the Settings frame)


def test_a_server_that_cannot_be_deleted_because_a_tunnel_uses_it_asks_whether_to_remove_the_tunnel_too():
    """The owner, 2026-10-19: "this server is off and when I delete it from here it is not deleted" - the 409 was a toast that went by."""
    app = _web("app.js")
    body = app[app.index("window.deleteServer = async (id, name) =>"): app.index("window.forgetKey = async")]
    assert "if (!/uses this server/.test(e.message)) { toast(\"✕ \" + e.message, \"bad\"); return; }" in body                      # (any other refusal is still said)
    assert "cannot be removed while the tunnel ${list} uses it. Remove the tunnel too, and then the server?" in body and "{danger: true}" in body
    assert "`/api/servers/${id}?tunnels=true`" in body and 'method: "DELETE"' in body
    assert "state.tunnelsCache" in body                                                                                         # (the tunnels it names are the ones the page already knows)


def test_the_abuse_defender_install_shows_its_log_in_a_box():
    """The owner, 2026-10-19: "when something is installed, put its log in the box"."""
    app = _web("app.js")
    body = app[app.index("window.srvAbuse = async (id, action) =>"): app.index("/* the result of the GRE test and of the filtering check")]
    assert "JSON.stringify({action, stream: true})" in body and 'id="ap-story"' in body and "followStory(r.id, $(\"#ap-story\"), 400)" in body and "toast(r.installed" not in body      # (the box follows the action; the toast of the result is gone)


def test_the_knowledge_tab_does_not_jump_and_a_pair_is_two_small_lines():
    """The owner, 2026-10-19 (a screenshot of Doctor -> Knowledge): "make the type smaller so that everything fits - the speeds and the red texts smaller, two rows" and "this page jumps - fix the jump".
    The Doctor page is drawn again every 15 s: the Knowledge box used to turn into "Reading what the Doctor knows..." (the page shrank), the scroll of the open tab went back to the top and the tab faded in again."""
    app, kn, css, doc = _web("app.js"), _web("knowledge.js"), _web("lab.css"), _web("doctor.css")
    # no jump: the box is filled at once from what was read last time; nothing is drawn again when nothing changed; the scroll is kept; the fade-in is not played again
    assert "window.knHtml = () => state.kn ? knMarkup(state.kn) : null;" in kn and "JSON.stringify(state.kn)" in kn and "was === JSON.stringify(k)" in kn and "sc.scrollTop = top;" in kn
    assert "${(window.knHtml && knHtml()) ||" in app and 'keep = shown && shown.id === "ap-t-" + apTab ? shown.scrollTop : -1' in app and 'tb.classList.add("still")' in app and "tb.scrollTop = keep;" in app
    assert "html body #page .ap-tasks .ap-tbody.still { animation: none !important; }" in doc
    # two small lines: the name, the types with their speed, the cuts, the age and the button on the first, what failed - written out - on the second; the prefix is as specific as the Doctor's own row rules
    row = "html body #page .ap-tasks .ap-row.kn-row"
    assert f"{row} {{ display: grid;" in css and 'grid-template-areas: "name n best cuts time btn" ". . bad bad bad bad"' in css
    assert f"{row} > .kn-bad {{ grid-area: bad; font-size: 9.5px;" in css and "white-space: normal; overflow-wrap: anywhere;" in css and "max-width: 230px" not in css.split(".kn-bad", 1)[1].split("}", 1)[0]          # (no longer cut with ...)
    assert f"{row} .kn-k {{" in css and f"{row} .kn-k b {{ font-weight: 800; font-size: 10px;" in css and 'html[data-mode="light"] body #page .ap-tasks .ap-row.kn-row .kn-k {' in css
    assert 'class="pill warn kn-cuts"' in kn and '<span class="kn-bad"' in kn


def test_the_knowledge_tab_shows_what_is_ready_in_each_cut_on_the_second_line():
    """The owner, 2026-11-02: the Doctor must be ready for the Iran server cut from abroad, the foreign server filtered, or both - and the page shows it. The pair stays two small lines (2026-10-19): the three chips
    sit on the second line, in the box of the red list of failed types."""
    kn, css = _web("knowledge.js"), _web("lab.css")
    assert "const knReady = p =>" in kn and "p.ready_for" in kn and all(key in kn for key in ("iran_cut", "foreign_cut", "both_cut")) and 'class="kn-rdy"' in kn
    assert '<span class="kn-bad" title="${esc(p.blocked.map(' in kn and ">${knReady(p)}${p.blocked.length ?" in kn            # (the chips are INSIDE the second line, not a third one)
    assert "rdy" not in css.split("kn-row {", 1)[1].split("}", 1)[0]                                                                   # (no third row in the grid)
    row = "html body #page .ap-tasks .ap-row.kn-row"
    assert f"{row} .kn-r {{" in css and f"{row} .kn-r.ready {{" in css and f"{row} .kn-r.maybe {{" in css and f"{row} .kn-r.none {{" in css and 'html[data-mode="light"] body #page .ap-tasks .ap-row.kn-row .kn-r {' in css


def test_the_type_list_has_best_of_the_day_which_the_panel_resolves_when_build_is_pressed():
    """The owner, 2026-10-19: "a tunnel mode that puts the best tunnel of the day on it"."""
    app = _web("app.js")
    assert 'const BK_AUTO = {key: "auto", title: "Automatic", transports: [{key: "trident", label: "Trident"}]};' in app and '{key: "best", label: "Best of the day"}' not in app          # (1.69.124: Trident beside it, tests/test_trident.py)
    assert 'bk.kinds = kd.kinds.some(k => k.key === "auto") ? kd.kinds : [BK_AUTO, ...kd.kinds];' in app and '"auto:best": "the type that connects best between these two servers today"' in app
    assert 'else if (K.key === "auto") options = ' in app and 'if (bk.kind === "auto") { box.innerHTML = ' in app and 'if (r.why) toast((r.trident ? "🔱 Trident, first strand: " : "★ Best of the day: ") + r.why, "ok");' in app


def test_the_list_names_the_tunnel_that_carries_the_users_while_they_are_on_the_standby(tmp_path):
    """The owner, 2026-11-26: "what is a standby? the list must show the tunnel that is connected" - the row drew only the main tunnel while the users' ports were on its standby."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")

    if node is None:
        import pytest

        pytest.skip("node is not installed here")

    app, css = _web("app.js"), _web("app.css")
    code = app[app.index("const sbOn = t =>"): app.index("\n", app.index("const sbNote = t =>"))]
    driver = tmp_path / "sb.js"
    driver.write_text("const esc = s => String(s); const ago = ts => '5m';\n" + code + "\nconst cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
                      "process.stdout.write(JSON.stringify(cases.map(c => [sbOn(c), c.standby && c.standby.kind ? sbLabel(c.standby.kind) : '', sbNote(c).includes('main tunnel')])));\n", encoding="utf-8")
    main = {"type": "backpack", "transport": "wss"}
    cases = [({**main, "standby": {"state": "in_use", "kind": "bpd:pck", "since": 1}}, [True, "BACKPACK · pck", True]),
             ({**main, "standby": {"state": "in_use", "kind": "bp:stealth", "since": 1}}, [True, "BACKPACK · stealth", True]),
             ({"type": "backhaul", "transport": "tcp", "standby": {"state": "in_use", "kind": "tcpmux", "since": 1}}, [True, "TCPMUX", True]),
             ({**main, "standby": {"state": "ready", "kind": "bpd:pck"}}, [False, "BACKPACK · pck", False]),
             ({**main, "standby": {"state": "off"}}, [False, "", False]),
             ({**main, "standby": {"state": "in_use"}}, [False, "", False]),
             (main, [False, "", False])]
    r = subprocess.run([node, str(driver)], input=json.dumps([c for c, _ in cases]), capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert r.returncode == 0, r.stderr[-600:]
    assert json.loads(r.stdout) == [want for _, want in cases]
    row = app.split("const row = t => {", 1)[1].split("const creating = false;", 1)[0]
    assert "${sbOn(t) ? `<span class=\"td-type ty-${esc(tunType(t))} sb-live\"" in row and "sbLabel(t.standby.kind)" in row and "standby carries the users" in row and row.count("<td") == 8       # (the Type cell; the row keeps its eight cells)
    assert "return bwMeterFor(t) + sbNote(t) + why;" in app and ".td-type.sb-live" in css                                                              # (the speed cell says its number is the main tunnel's; the amber look)


def test_the_standby_bar_has_a_make_main_button_while_the_users_stand_on_the_standby():
    """The owner, 2026-11-26: "this tunnel must go and the one that is connected must be the tunnel"."""
    app = _web("app.js")
    assert '"in_use" ? b("Back now"' in app and 'b("Make main", `tunStandbyPromote(${id})`' in app and "window.tunStandbyPromote = async id =>" in app
    assert "`/api/tunnels/${id}/standby/promote`" in app and 'apStoryWindow(r.id, "Making the standby the main tunnel")' in app


def test_services_is_one_group_of_the_menu_with_pasarguard_l2tp_and_the_gaming_dns():
    """1.69.378 (the owner, 2026-12-23: "change the Panel part to Services and remove all the parts of Panel; only one part stays, for managing the PasarGuard panel; bring the L2TP service and the gaming DNS into this part")."""
    css = (WEB / "app.css").read_text(encoding="utf-8")
    l2 = (WEB / "l2tp.js").read_text(encoding="utf-8")
    head = re.search(r'<a data-group="services"[^>]*>.*?<span>([^<]+)</span></a>', NAV, re.DOTALL)
    assert head and head.group(1) == "Services" and "data-page" not in head.group(0).split(">", 1)[0]          # (the head is no page of its own)
    inside = re.findall(r'<a data-page="([a-z0-9]+)" data-in="services"[^>]*>.*?<span>([^<]+)</span></a>', NAV, re.DOTALL)
    assert inside == [("pgpanel", "PasarGuard"), ("l2tp", "L2TP"), ("gamedns", "Gaming DNS")]
    assert "<span>Panel</span>" not in NAV and NAV.index('data-group="services"') < NAV.index('data-page="pgpanel"')
    assert re.search(r'<a data-page="l2tp" data-in="services"[^>]* hidden>', NAV)          # (shown only where the install has the feature)
    assert "'#nav a[data-page=\"l2tp\"]').forEach(a => { a.hidden = !L2TP_UI; })" in APP
    # the group is made of pages: its head opens the first one, and one page alone is a plain item
    assert 'nav.querySelectorAll(":scope > a[data-group]").forEach(head => {' in APP and 'if (kids.length < 2) { head.remove(); return; }' in APP and 'g.dataset.kind = "pages";' in APP
    assert 'const inside = g.dataset.kind === "pages" ? !!g.querySelector(`.nav-sub a[data-page="${page}"]`) : g.dataset.page === page;' in APP
    # the tabs of PasarGuard are in the bar under the header, not in the menu
    assert 'pgpanel: LITE ? [] : of("pgpanel")' not in APP and _tabs("pgpanel") == [("settings", "General"), ("users", "Users"), ("configs", "Configs"), ("admins", "Admins")]
    assert 'pgpanel: ["PasarGuard", ' in APP and 'l2tp: ["L2TP", ' in APP
    # L2TP is a page of its own: no tab of Network, and what still asks for the old tab gets the page
    assert '"🔐 L2TP"' not in APP.split("const SUB = {", 1)[1].split("\n};", 1)[0] and 'if (s === "l2tp")' not in APP
    assert 'if (page === "tunnels" && tab === "l2tp") { page = "l2tp"; tab = undefined; }' in APP and 'if (page === "l2tp" && !L2TP_UI) { page = HOME; tab = undefined; }' in APP
    assert 'if (alias === "l2tp" && !L2TP_UI) return false;' in APP and 'const l2Here = () => state.page === "l2tp";' in l2
    assert "PAGES.l2tp = async function l2Wait() {" in APP and "PAGES.l2tp = async () => {" in l2
    # the rail, a phone and the old layout: the pages are items like the others and the head is not drawn
    assert '@media (max-width: 1180px) { nav#nav .nav-g[data-kind="pages"] .nav-sub { display: contents; } html body nav#nav .nav-g[data-kind="pages"] > .nav-gh > a { display: none !important; } }' in css
    assert 'document.querySelectorAll("#nav a[data-page]:not(.nav-off):not([hidden]):not([data-sub])")' in APP          # (the small search of the Dashboard lists pages, never the head of a group)


def test_the_first_page_is_called_overview_in_the_menu_and_on_its_head():          # (1.69.408; the owner, 2026-12-24, with a picture of the menu item: "this one becomes Overview"; its address stays #dashboard)
    web = Path(__file__).resolve().parents[1] / "nikatel" / "web"
    html, js = (web / "index.html").read_text(encoding="utf-8"), (web / "app.js").read_text(encoding="utf-8")
    assert "<span>Overview</span></a>" in html and '<h1 id="title">Overview</h1>' in html and ">Dashboard<" not in html
    assert 'dashboard: ["Overview", ' in js and 'data-page="dashboard"' in html
