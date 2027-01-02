from fastapi import APIRouter

from . import accounts as accounts_api
from . import (
    actions,
    ai,
    alerts,
    auth,
    autopilot,
    balance,
    bale,
    configs,
    costs,
    dns,
    engines,
    events,
    failover,
    gateway,
    jobs,
    l2tp,
    license,
    nodes,
    panels,
    pg_access,
    pg_admin,
    pg_client_templates,
    pg_configs,
    pg_cores,
    pg_hosts,
    pg_kinds,
    pg_nodes,
    pg_roles,
    pg_system,
    pg_update,
    pg_usage,
    pg_users,
    radar,
    servers,
    shopbot,
    system,
    tunnels,
)
from . import aiwatch as aiwatch_api
from . import analyst as analyst_api
from . import best as best_api
from . import bigpacket as bigpacket_api
from . import checkall as checkall_api
from . import commander as commander_api
from . import detour as detour_api
from . import directlook as directlook_api
from . import dnsenc as dnsenc_api
from . import doctor as doctor_api
from . import farstandby as farstandby_api
from . import gamedns as gamedns_api
from . import googleexit as googleexit_api
from . import hardening as hardening_api
from . import natout as natout_api
from . import onward as onward_api
from . import outbound as outbound_api
from . import profiles as profiles_api
from . import replace as replace_api
from . import reviewer as reviewer_api
from . import setup as setup_api
from . import speedcap as speedcap_api
from . import standin as standin_api
from . import statuspage as statuspage_api
from . import tokens as tokens_api
from . import twin as twin_api
from . import watch as watch_api

router = APIRouter(prefix="/api")

for mod in (auth, system, natout_api, servers, profiles_api, nodes, tunnels, events, jobs, alerts, actions, gateway, configs, costs, panels, shopbot, ai, engines, autopilot, radar, failover, l2tp, license, balance, bale, dns, analyst_api, tokens_api, checkall_api, best_api, doctor_api, dnsenc_api, bigpacket_api, hardening_api, reviewer_api, commander_api, accounts_api, outbound_api, onward_api, detour_api, farstandby_api, twin_api, standin_api, directlook_api, watch_api, googleexit_api, aiwatch_api, replace_api, setup_api, speedcap_api, statuspage_api, gamedns_api, pg_access, pg_nodes, pg_cores, pg_admin, pg_roles, pg_client_templates, pg_system, pg_usage, pg_users, pg_hosts, pg_kinds, pg_update, pg_configs):
    router.include_router(mod.router)
