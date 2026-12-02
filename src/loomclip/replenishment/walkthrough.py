"""补件单业务走查：一条脚本串起凑量、仲裁、幂等实领、撤单退回、超期与报缺。

固定时钟便于复现；CLI `python -m loomclip replenish-demo` 运行。
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from ..desk import SparesDesk
from ..fixtures import load_scenario, load_settings, stage_initial

DEMO_NOW = 1780000500
SEARCH_QUERY = {'text': '剑杆夹头', 'needle_gap': 3.2, 'at': 1780000400,
                'subject': '二排剑杆织机停机补件', 'request_id': 'demo-spares-query'}

STOCK_REGISTER = {'rows': [
    {'identifier': 'spares-north', 'on_hand': 3, 'qualified': True, 'note': '最后一批原厂夹纬器'},
    {'identifier': 'spares-central', 'on_hand': 2, 'qualified': True, 'note': '合格短耳替补夹纬器'},
    {'identifier': 'spares-west', 'on_hand': 0, 'qualified': True, 'note': '岛式夹纬器本批无库存'},
    {'identifier': 'spares-training', 'on_hand': 2, 'qualified': False, 'note': '测绘隔离样本禁止领用'},
    {'identifier': 'spares-aux-gripper', 'on_hand': 4, 'qualified': True, 'note': '合格通用夹纬附件'},
]}


def run_replenishment_demo(settings=None):
    settings = settings or load_settings()
    with TemporaryDirectory(prefix='loomclip-replenish-') as home:
        clock = {'now': DEMO_NOW}
        desk = SparesDesk(Path(home) / 'replenish.sqlite3', settings, clock=lambda: clock['now'])
        return replenishment_walkthrough(desk, clock)


def replenishment_walkthrough(desk, clock=None):
    clock = clock or {'now': DEMO_NOW}
    stage_initial(desk, load_scenario())
    stock = desk.manage('stock', STOCK_REGISTER)

    # 1) 普通补件单 A：单一料号 spares-north 要 3 件，正好占住最后一批。
    order_a = desk.replenish({
        'order_id': 'RP-DEMO-A', 'subject': '二排织机停机-普通补件', 'urgent': False,
        'identifier': 'spares-north', 'quantity': 3, 'query': SEARCH_QUERY,
        'note': '剑杆夹头磨损停机'}, 'mechanic-zhang')

    # 2) 合格推荐凑量：A 之后 north 余量为 0；普通单 S 用 north3 + central2 凑 5。
    order_sub = desk.replenish({
        'order_id': 'RP-SUB-1', 'subject': '三排织机批量更换', 'urgent': False,
        'identifier': 'spares-north', 'quantity': 5, 'query': SEARCH_QUERY}, 'mechanic-wang')

    # 3) 急修单 B 并发争最后一批：免费余量只剩……（north/central 均被占位），
    #    仲裁把 A（普通单）在 north 上的 3 件未领占位裁定腾给急修 B；
    #    west 无库存，B 的 4 件由仲裁腾挪 3 + ……此处需求 4，仲裁缺口 3 后补齐。
    order_b = desk.replenish({
        'order_id': 'RP-URGENT-2', 'subject': '一排织机断纬急修', 'urgent': True, 'priority': 20,
        'identifier': 'spares-north', 'quantity': 4, 'query': SEARCH_QUERY,
        'note': '急修，机台停台等待'}, 'mechanic-li')

    # 4) 仓库确认 B 实领仲裁得来的 3 件；同确认号重试只生效一次。
    pickup_b_north = desk.confirm_pickup('warehouse-chen', {
        'confirmation_id': 'CFM-URGENT-NORTH-1', 'order_id': 'RP-URGENT-2',
        'items': [{'identifier': 'spares-north', 'quantity': 3}]})
    pickup_b_north_retry = desk.confirm_pickup('warehouse-chen', {
        'confirmation_id': 'CFM-URGENT-NORTH-1', 'order_id': 'RP-URGENT-2',
        'items': [{'identifier': 'spares-north', 'quantity': 3}]})

    # 5) A 单回读：north 行显示 3 件中 2… 本脚本中 A 被整笔腾挪 3 件，
    #    其 central 凑量行仍在；这里回读 A 与 B 的最终状态。
    order_a_view = desk.replenishment_order('mechanic-zhang', 'RP-DEMO-A')
    order_b_view = desk.replenishment_order('mechanic-li', 'RP-URGENT-2')

    # 6) 撤单：C 单领通用附件 3 件，先实领 1 件再撤单，只退回未领的 2 件。
    order_c = desk.replenish({
        'order_id': 'RP-CANCEL-4', 'subject': '四排织机附件补件',
        'identifier': 'spares-aux-gripper', 'quantity': 3}, 'mechanic-zhao')
    pickup_c = desk.confirm_pickup('warehouse-chen', {
        'confirmation_id': 'CFM-CANCEL-1', 'order_id': 'RP-CANCEL-4',
        'items': [{'identifier': 'spares-aux-gripper', 'quantity': 1}]})
    cancel_c = desk.cancel_replenishment('mechanic-zhao',
                                         {'order_id': 'RP-CANCEL-4', 'reason': '机台已修复，撤单'})

    # 7) 超期：D 单占位 2 件，把时钟拨过有效期后扫描，未领占位自动退回。
    order_d = desk.replenish({
        'order_id': 'RP-EXPIRE-5', 'subject': '五排织机补件',
        'identifier': 'spares-aux-gripper', 'quantity': 2,
        'expires_at': DEMO_NOW + 100}, 'mechanic-sun')
    clock['now'] = DEMO_NOW + 200
    expire_report = desk.expire_replenishment({})

    # 8) 报缺 + 保留裁定：普通单 E 要 central 2 件，central 被 RP-SUB-1 占位，
    #    非急修无权动用原单占位，系统裁定原单保留，E 报缺。
    order_e = desk.replenish({
        'order_id': 'RP-SHORT-6', 'subject': '六排织机补件', 'urgent': False,
        'identifier': 'spares-central', 'quantity': 2, 'query': SEARCH_QUERY}, 'mechanic-zhou')

    balances = desk.replenishment_balances()
    return {
        'now': clock['now'],
        'stock_loaded': stock,
        'steps': {
            'A_normal_holds_last_batch': order_a,
            'S_substitution_fills_gap': order_sub,
            'B_urgent_arbitration': order_b,
            'B_pickup_north': pickup_b_north,
            'B_pickup_retry_duplicate': pickup_b_north_retry,
            'A_after_arbitration': order_a_view,
            'B_current': order_b_view,
            'C_issued': order_c,
            'C_partial_pickup': pickup_c,
            'C_cancelled_release_unpicked': cancel_c,
            'D_expiring_order': order_d,
            'expire_sweep': expire_report,
            'E_shortage_and_retain': order_e,
            'balances': balances,
        },
    }
