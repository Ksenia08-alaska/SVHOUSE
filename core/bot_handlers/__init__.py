from aiogram import Router
from .common import router as common_router
from .worker import router as worker_router
from .client import router as client_router
from .foreman import router as foreman_router
from .qa import router as qa_router
from .accountant import router as accountant_router
from .manager import router as manager_router
from .verification import router as verification_router
from .ai_fallback import router as ai_fallback_router

main_router = Router()

main_router.include_router(common_router)
main_router.include_router(worker_router)
main_router.include_router(client_router)
main_router.include_router(foreman_router)
main_router.include_router(qa_router)
main_router.include_router(accountant_router)
main_router.include_router(manager_router)
main_router.include_router(verification_router)
# ВАЖНО: ai_fallback_router должен быть подключён ПОСЛЕДНИМ — это
# страховочная сетка, которая должна проверяться только после того, как
# ни один специфичный обработчик (в любом из файлов выше) не подошёл.
main_router.include_router(ai_fallback_router)
