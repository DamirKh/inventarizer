# Анализ сканирования: RSLogix vs CIP_IRT

Источник — pcap-файлы в `tmp/scans` (в репозиторий не входят). Анализ
выполнен `tshark` 4.2.2. Реальные IP, серийники и имена в документе заменены
на условные.

## Захваты

| Файл | Что внутри |
|---|---|
| `rslinx_p33jar.pcapng` | полный обход P33JAR в RSLinx/RSLogix |
| `normal_scan_p33jar.pcapng` | обычный скан CIP_IRT |
| `prescan_p33jar.pcapng` | предварительный/глубокий скан CIP_IRT |
| `cipirt_capture.pcapng` | старый скан CIP_IRT на другом объекте |
| `cipirt_capture_p23NBR...` | CIP_IRT на объекте с PCIC/RN15S |
| `rslinx_23NBR...` | частичные захваты RSLogix на том же объекте |

## RSLinx/RSLogix

- Одна TCP-сессия на точку входа; в окне захвата нет RegisterSession.
- Обход — UCMM `Unconnected Send` через `SendRRData`, без Forward Open.
- Route path задаёт всё дерево:

```text
Backplane / 2                         локальный слот 2
Backplane / 2 -> Port 2 / 13          узел ControlNet 13
... -> Backplane / 1                  слот 1 удалённого шасси
... -> Port 2 / 3                     вложенный ControlNet
```

- Для Logix-шасси читается class `0x66`: размер, `mod_addr`, серийник,
  ревизия. Входной слот (`mod_addr`) при опросе пропускается.
- `1784-PCIC` и `2711P-RN15S` class `0x66` не отдают. RSLogix опрашивает
  виртуальный backplane до 100 слотов.
- `1794-ACNR15` (Flex): class `0x78` возвращает список модулей, затем
  identity читается по слотам.
- ControlNet-узлы опрашиваются 0..99; найденные адаптеры могут вести внутрь
  ещё одного шасси и, реже, во вложенный ControlNet.
- Таймауты: около 2.9 с для локальных путей и до 14.8 с для глубоких
  маршрутов; повторные запросы используются для устойчивости.
- Обогащение: class `0x64` (имя программы ПЛК), class `0xF0/0x84` (номер
  CN-узла).

## CIP_IRT

- Новый `CIPDriver` на каждый слот/узел: сотни RegisterSession/Unregister.
- Часть browsing-запросов идёт через connected messaging (Forward Open).
- На P33JAR `normal_scan` сделал 156 маршрутов глубиной 3+ перехода против
  485 у RSLogix; `prescan` — 266.
- На P33JAR оба варианта всё же нашли те же 137 реальных устройств, что и
  RSLogix (разница — служебный `RSLinx Server`).
- На объектах, где адаптер не отвечает на class `0x66`, рекурсия CIP_IRT
  зависела от `get_backplane_sn()` и теряла содержимое удалённых шасси.
- В старом коде также встречался опрос порта 2 у DeviceNet-модуля
  (1756-DNB), что давало десятки лишних запросов.

## Что реализовано в Inventarizer

- `irt/scan/cip.py`: одна сессия, route path, UCMM, повторы.
- `irt/scan/tree.py`: рекурсивный обход, product-specific fallbacks,
  защита от циклов по серийникам модулей и backplane шасси. Локальные слоты
  записываются раньше спуска в ControlNet, чтобы петлевой маршрут не подменял
  реальное место модуля.
- Схема v19: миграция убирает дубли шасси, которые старый скан мог создать
  при возврате ControlNet в уже пройденный backplane.
- `irt/scan/tree.py` + `docs/architecture.md`: виртуальные backplane не
  создают asset шасси.
- Обогащение: `program_name` (class `0x64`) и `cn_node` (схема v19).
- Входной адаптер удалённого шасси сохраняет свой слот (`mod_addr` из CIP
  class `0x66`) в `attrs.slot`: адрес узла ControlNet не содержит физической
  позиции модуля.
- Тесты: `tests/test_scan_tree.py`, golden-фикстура
  `tests/data/p33jar_topology.json` с обезличенными серийниками.

## Ограничения проверки

Полный живой прогон на P33JAR пока недоступен. Тестовый стенд `192.168.0.140`
с этой машины принимает TCP, но не отвечает на ENIP RegisterSession, поэтому
живой смоук-тест отложен. Сложные случаи проверяются golden-фикстурой,
построенной по `rslinx_p33jar`.
