"""重启脚本的进程筛选：不能把脚本自己或它的启动器算进「旧控制台」一起杀掉。

线上出现过点了「重启控制台」后窗口停在「正在结束旧控制台进程…」、新控制台没起来的现象：
候选 PID 里混进了启动链上的进程（包装用的 python / 启动器），一杀就把脚本自身带走了。
"""

import restart_console as rc


def test_ancestor_ids_walks_to_root():
    parents = {100: 50, 50: 40, 40: 0}

    assert rc._ancestor_ids(100, parents) == {50, 40}


def test_ancestor_ids_ignores_cycle():
    parents = {100: 50, 50: 100}

    assert rc._ancestor_ids(100, parents) == {50}


def test_ancestor_ids_unknown_pid():
    assert rc._ancestor_ids(999, {100: 50}) == set()


def test_filter_pids_drops_self_and_ancestors():
    parents = {100: 50, 50: 40, 40: 0}
    exclude = {100} | rc._ancestor_ids(100, parents)

    assert rc._filter_pids([10, 40, 50, 100, 20], exclude) == [10, 20]


def test_filter_pids_keeps_real_console():
    assert rc._filter_pids([22504], {100, 50}) == [22504]


def test_python_process_name_check():
    assert rc._is_python("python.exe")
    assert rc._is_python("pythonw.exe")
    assert not rc._is_python("chrome.exe")
    assert not rc._is_python("")
