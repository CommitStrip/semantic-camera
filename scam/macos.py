"""macOS 值守工作站版独立入口：python -m scam.macos。"""

import sys

from .editions import MACOS_WORKSTATION, platform_error
from .instance_lock import single_instance
from .win11 import run_workstation_main
from .win11_convergence import main as convergence_runtime
from .win11_launcher import bundled_model_path
from .win11_setup import run_first_use_setup

#: 产品默认运行面 = 收敛主链。保留模块级别名供桌面壳及测试注入。
run_runtime = convergence_runtime


@single_instance
def main(argv=None):
    return run_workstation_main(
        argv,
        edition=MACOS_WORKSTATION,
        log_prefix="macOS",
        platform_error_fn=platform_error,
        setup_fn=run_first_use_setup,
        bundled_model_fn=bundled_model_path,
        runtime_fn=run_runtime,
    )


if __name__ == "__main__":
    sys.exit(main())
