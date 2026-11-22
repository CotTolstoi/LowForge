"""Localize harness-owned metadata; never translate task goals or source files."""
import copy
import json

TEXT = {
    'Проєкт не є Git-репозиторієм.':'The project is not a Git repository.',
    'Git недоступний у PATH.':'Git is unavailable in PATH.',
    'Не вдалося безпечно прочитати Git-стан (таймаут або помилка запуску).':'Git status could not be read safely (timeout or startup failure).',
    'Git-діагностика недоступна:':'Git diagnostics unavailable:',
    'підготовлені зміни':'staged changes','зміни:':'changes:','немає':'none',
    '[діагностику обрізано]':'[Diagnostics truncated]',
    'Індекс символів не знайшов оголошень у підтримуваних мовах.':'The symbol index found no supported declarations.',
    '[індекс обрізано; використайте search для точного пошуку]':'[Index truncated; use search for exact matches]',
    'Пошук не знайшов відповідних рядків.':'Search found no matching lines.',
    'Символ не знайдено.':'Symbol not found.',
    'Некоректний діапазон рядків':'Invalid line range',
    'write потребує рядка content':'write requires a string content field',
    'edit.old має зустрічатися рівно один раз:':'edit.old must occur exactly once:',
    'Файл для видалення не існує:':'File to delete does not exist:',
    'Невідомий тип дії:':'Unknown action type:',
    'Завеликий вміст файла:':'File content is too large:',
    'Некоректний шлях; використовуйте відносні шляхи з /':'Invalid path; use relative paths with /',
    'Заборонений шлях:':'Forbidden path:',
    'Посилання та junction заборонені:':'Symlinks and junctions are forbidden:',
    'Шлях виходить за межі проєкту':'Path is outside the project',
    'Файл завеликий:':'File is too large:',
    'search.query має містити від 1 до 400 символів':'search.query must contain 1 to 400 characters',
    'symbols.query має бути назвою одного символу':'symbols.query must name one symbol',
    'Виконуйте пошук, символи й LSP окремим кроком до редагування файлів':'Run search, symbols and LSP in a separate step before editing files',
    'MCP-виклик має бути окремим кроком; перевірте результат перед наступною дією':'An MCP call must be a separate step; inspect its result before the next action',
    'MCP arguments мають бути JSON-об’єктом':'MCP arguments must be a JSON object',
    'Потрібні actions, verify=true або finish=true':'Return actions, verify=true or finish=true',
    'Не знайдено жодного тесту; це не успішна перевірка.':'No tests were discovered; verification did not pass.',
    'Перевищено таймаут або ліміт виводу.':'Timeout or output limit exceeded.',
    '[Середину виводу скорочено; збережено початок і кінець]':'[Middle omitted; beginning and end retained]',
    '[Середину виводу скорочено]':'[Middle omitted]',
    'Інструмент не знайдено:':'Tool not found:',
    'Зміна початкового тесту заборонена:':'Changing an original test is forbidden:',
    'Додайте окремий тест або вимкніть захист у налаштуваннях.':'Add a separate test or disable protection in settings.',
    'Структурні помилки:':'Structural errors:',
    'відсутній ресурс':'missing resource',
    'Синтаксис і локальні ресурси: OK':'Syntax and local resources: OK',
    'Структура і синтаксис':'Structure and syntax',
    'Основні':'Primary',
    'API недоступний:':'API unavailable:',
    'Відповідь API перевищує локальну межу':'API response exceeds local limit',
}


def text(value):
    if not isinstance(value,str):return value
    for old,new in TEXT.items():value=value.replace(old,new)
    return value


def localize_request(body):
    result=copy.deepcopy(body)
    for message in result.get('messages',[]):
        if message.get('role')!='user' or not isinstance(message.get('content'),str):continue
        try:value=json.loads(message['content'])
        except ValueError:continue
        if not isinstance(value,dict) or 'goal' not in value or 'observations' not in value:continue
        for key in ('repository_index','source_git_status','feedback','history_digest','verification_report'):
            if key in value:value[key]=text(value[key])
        for check in value.get('verification',{}).values():
            if isinstance(check,dict):
                for key in ('report','label'):
                    if key in check:check[key]=text(check[key])
        for name,content in value.get('observations',{}).items():
            if name.startswith(('search/','symbols/','lsp/','mcp/')):
                value['observations'][name]=text(content)
        message['content']=json.dumps(value,ensure_ascii=False,separators=(',',':'))
    return result
