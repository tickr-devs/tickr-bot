# Ayuda de Tickr.bot

Ayuda para quien usa el bot. Las mismas filas en inglés: [en.md](en.md), donde también se explica
qué es este archivo.

"La app de su bróker" es donde usted ve y cierra posiciones sin el bot. "ET" es la hora de Nueva
York.

## Configurar

1. **Inicie sesión.** Use la cuenta a la que llegó su invitación y agregue una llave de acceso.
2. **Conecte su bróker.** Usted inicia sesión en la página del propio bróker y elige qué permitir.
   El bot nunca ve su contraseña del bróker.
3. **Elija la cuenta.** El bot empieza en trading simulado: precios reales, sin dinero real.
4. **Revise la cuenta.** El bot lee su saldo, sus posiciones y sus órdenes abiertas. No envía nada.
   Una posición que usted abrió sigue siendo suya: el bot no la vende ni opera esa acción mientras
   usted la tenga.
5. **Fije sus límites.** Empiece por la pérdida por operación y la pérdida por día. Vea "Ajustes".
6. **Revise las notificaciones.** Envíe una alerta de prueba. Si no llega a su teléfono, permita las
   notificaciones de Tickr.bot en los ajustes del teléfono y envíela otra vez.
7. **Inicie el bot.** Primero se revisa a sí mismo y dice qué falta si no puede arrancar.

## Tres cosas que debe saber

- **El stop.** De 9:30 a 16:00 ET cada posición tiene una orden stop en su bróker. Funciona aunque
  el bot se quede en silencio. Antes de las 9:30 y después de las 16:00 el bróker no acepta esa
  orden, así que el bot vigila el precio por sí mismo. Si el bot se queda en silencio en esas horas,
  nada limita la pérdida.
- **Un stop no promete un precio.** Tras una suspensión o un movimiento brusco, la venta puede
  ejecutarse muy por debajo del stop. La pérdida puede ser mayor que la prevista.
- **Pausar, detener y cerrar son cosas distintas.** Pausar las entradas detiene las compras nuevas y
  conserva las posiciones. Detener el bot también termina su propia vigilancia del precio. "Cerrar
  todo" vende.

## Ajustes

Un límite más estricto funciona de inmediato. Uno más amplio pide Face ID o Touch ID y funciona
desde la próxima sesión. Las filas de abajo indican cuándo es distinto.

| Código | Qué hace | Cómo elegir |
| --- | --- | --- |
| `risk.planned_loss_usd` | La pérdida que usted acepta en una operación si se ejecuta su stop. El bot compra menos acciones cuando el stop está lejos. | Elija una suma que pueda perder varias veces en un día. Es un plan, no un tope: un salto de precio puede costar más. |
| `risk.position_notional_cap_usd` | El máximo de dinero en una posición al abrirla. | Bájelo para repartir el dinero entre más acciones. |
| `risk.max_daily_loss_usd` | Lo máximo que el bot prevé perder en un día. Cuenta las operaciones cerradas, el riesgo de las abiertas y el de la siguiente. | Al alcanzarlo, no hay operaciones nuevas hoy. Las posiciones abiertas conservan sus stops. |
| `risk.min_daily_room_usd` | Cuánto debe quedar del límite diario para una operación nueva. | Súbalo si no quiere operaciones muy pequeñas cerca del límite. |
| `risk.max_weekly_loss_usd` | El mismo límite para la semana, de lunes a hoy. 0 lo desactiva. | Úselo junto con el límite diario. |
| `risk.stop_out_streak_limit` | Cuántos stops seguidos con pérdida terminan el día. 0 lo desactiva. | Un número bajo termina antes los días malos y también se pierde las recuperaciones. |
| `risk.max_open_positions` | El máximo de posiciones abiertas a la vez. | Menos posiciones son más fáciles de seguir y de cerrar a mano. |
| `risk.max_working_entries` | El máximo de órdenes de compra en espera a la vez. | Déjelo así, salvo que muchas órdenes esperen sin ejecutarse. |
| `risk.symbol_cooldown_after_loss_enabled` | Deja en paz una acción por un tiempo después de cerrarla con pérdida. | Manténgalo activado para no comprar otra vez la misma acción que cae. |
| `risk.symbol_cooldown_minutes_after_loss` | Cuánto dura esa pausa. | Una pausa más larga significa menos operaciones repetidas. |
| `risk.max_entry_rest_bars` | Cuántos minutos puede esperar una orden de compra antes de cancelarse. | Una espera más corta significa menos compras a un precio viejo. |
| `risk.max_quote_age_seconds` | Qué tan viejo puede ser un precio cuando el bot decide. | Déjelo así. Un número mayor permite actuar con precios más viejos. |
| `risk.max_clock_skew_seconds` | Cuánto puede adelantarse la hora de un precio al reloj del bot. | Déjelo así. Protege contra horas equivocadas. |
| `risk.buying_power_max_age_seconds` | Qué tan vieja puede ser la última lectura de su poder de compra. | Déjelo así. Un número mayor puede causar órdenes rechazadas. |
| `risk.entry_snapshot_interval_seconds` | Cada cuánto pide el bot un precio nuevo mientras una compra espera y su precio en vivo es demasiado viejo. | Déjelo así. El cambio espera hasta que no haya posiciones abiertas. |
| `session.premarket_enabled` | Permite operar antes de las 9:30 ET. El cambio funciona desde la próxima sesión. | Actívelo solo si acepta operaciones sin stop en el bróker. |
| `session.postmarket_enabled` | Permite operar después de las 16:00 ET. El cambio funciona desde la próxima sesión. | Lo mismo: el bot vigila el stop por sí mismo. |

### Cuando no se acepta un ajuste

Nada cambia cuando el bot rechaza un valor.

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `BELOW_MINIMUM`, `ABOVE_MAXIMUM`, `OFF_STEP` | El número está fuera del rango o del paso permitido. | Escriba un número que la pantalla permita. |
| `RULE_BROKEN` | El valor no encaja con otro ajuste. | Cambie también el otro ajuste. El mensaje dice cuál es. |
| `WRONG_TYPE`, `VALUE_MISSING` | El valor está vacío o es de otro tipo. | Escríbalo otra vez. |
| `UNKNOWN_KEY` | Esta versión del bot no tiene ese ajuste. | Actualice la app. |
| `ENGINEERING_KEY`, `CLOSED_KEY` | El ajuste no se puede cambiar desde una app. | Nada. |

## Por qué el bot no compra

Casi nada de esto requiere que usted haga algo: no operar suele ser el resultado correcto. Nada de
esto impide que el bot proteja y cierre lo que ya está abierto.

### El bot o el día

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `bot_stopped` | El bot está detenido. | Inícielo cuando quiera que opere. |
| `bot_starting`, `startup_reconcile`, `RECONCILIATION_NOT_DONE` | El bot está arrancando y compara sus registros con su bróker. | Espere. Si dura mucho, contacte a soporte. |
| `bot_stopping`, `shutting_down` | El bot se está deteniendo. | Espere a que se detenga. |
| `entry_stop`, `ENTRY_STOP_SET` | Las entradas nuevas están pausadas. | Presione "Reanudar entradas" cuando esté listo. |
| `watchdog_started` | El bot se inició solo para cuidar una operación abierta. Las entradas nuevas lo esperan a usted. | Revise sus posiciones y contacte a soporte para permitir entradas otra vez. |
| `no_session_today`, `HALF_DAY` | Hoy el mercado está cerrado, o es una media jornada que el bot omite. | Nada. |
| `outside_regular_session`, `OUTSIDE_REGULAR_SESSION`, `market_closed` | El mercado está cerrado ahora, o no se opera en esta parte del día. Si hay un cierre en espera, el stop sigue. | Nada. Para cerrar una posición ahora, use la app de su bróker. |
| `before_first_entry`, `BEFORE_FIRST_ENTRY`, `after_last_entry`, `AFTER_LAST_ENTRY` | Es muy temprano o muy tarde para una operación nueva. | Nada. |
| `strategy_not_extended`, `STRATEGY_NOT_EXTENDED` | El bot no abre operaciones en esta parte del día. | Nada. |
| `calendar_unknown`, `CALENDAR_UNKNOWN`, `CALENDAR_DAY_MISMATCH`, `SESSION_TIMES_INVALID` | El bot no puede saber cuándo abre hoy el mercado, así que no opera. | Contacte a soporte. |
| `strategy_not_loaded`, `entries_not_wired`, `DECISION_NOT_ACTIVE` | El modelo de trading no está cargado o no es el activo. | Contacte a soporte. |
| `CLOCK_INVALID`, `disk_low` | El servidor del bot tiene un problema con su reloj o su disco. | Contacte a soporte. |

### Sus límites

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `daily_ceiling`, `DAILY_CEILING` | No queda margen en el límite de pérdida de hoy. | Nada. Se vuelve a operar el próximo día de mercado. |
| `weekly_ceiling`, `WEEKLY_CEILING` | No queda margen en el límite de pérdida de esta semana. | Nada. Se vuelve a operar la próxima semana. |
| `stop_out_streak`, `STOP_OUT_STREAK` | Demasiados stops seguidos hoy. | Nada. Se vuelve a operar el próximo día de mercado. |
| `daily_money_unknown`, `DAILY_MONEY_UNKNOWN`, `DAILY_MONEY_INVALID`, `weekly_money_unknown`, `WEEKLY_MONEY_UNKNOWN`, `WEEKLY_MONEY_INVALID` | Aún no se conoce un precio o una comisión de una operación cerrada, así que el bot no puede contar la pérdida. | Espere. Si sigue igual al día siguiente, contacte a soporte. |
| `POSITION_LIMIT_REACHED`, `WORKING_ENTRY_LIMIT_REACHED` | Se alcanzó el máximo de posiciones u órdenes en espera. | Nada, o suba el límite. |
| `own_trade_open`, `OWN_POSITION_OPEN`, `OWN_ORDER_WORKING` | El bot ya tiene esta acción o una orden en ella. | Nada. |
| `SYMBOL_COOLDOWN` | Esta acción acaba de cerrarse con pérdida. | Nada. La pausa termina sola. |
| `NOTIONAL_OVER_CAP`, `PLANNED_LOSS_OVER_LIMIT` | La operación sería mayor de lo que permiten sus límites. | Nada. |
| `QUANTITY_BELOW_ONE` | Sus límites no permiten ni una acción. | Nada. Si pasa a menudo, su pérdida por operación o su límite por posición es bajo para estos precios. |
| `BUYING_POWER_SHORT` | No hay suficiente poder de compra. | Agregue dinero o cierre una posición. |
| `BUYING_POWER_UNKNOWN`, `EQUITY_UNKNOWN` | El bróker no ha dicho cuánto dinero hay disponible. | Espere. Si dura mucho, revise la conexión con el bróker. |

### La acción o su precio

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `DECISION_NOT_ENTER`, `SETUP_INVALIDATED`, `PRICE_OUTSIDE_WINDOW` | El modelo no eligió esta acción, o el precio se alejó antes de la orden. | Nada. |
| `SPREAD_TOO_WIDE`, `PRICE_COLLAR_BREACH`, `PRICE_COLLAR_UNKNOWN` | La diferencia entre compradores y vendedores es muy grande, o el precio saltó. | Nada. |
| `QUOTE_MISSING`, `QUOTE_STALE`, `QUOTE_INVALID`, `QUOTE_TIME_INVALID`, `QUOTE_SYMBOL_MISMATCH` | No hay un precio reciente y válido de esta acción. | Nada. |
| `market_feed_down`, `watch_blind` | Los precios en vivo no llegan al bot. Fuera de 9:30 a 16:00 ET vende una posición cuyo precio no puede ver. | Espere. Si tiene una posición, mírela en la app de su bróker. |
| `INSTRUMENT_HALTED`, `INSTRUMENT_CLOSE_ONLY`, `INSTRUMENT_DENIED`, `INSTRUMENT_NOT_TRADABLE`, `TRADABILITY_UNKNOWN` | La acción está suspendida, o el bróker no permite comprarla ahora. | Nada. |
| `COUNT_INVALID`, `DECISION_INCOMPLETE`, `DECISION_INVALID`, `ORDER_PRICES_MISSING`, `ORDER_PRICES_INVALID`, `QUANTITY_NOT_WHOLE`, `ENGINE_REFUSED` | Falló la revisión que el propio bot hace de la operación, así que no la envió. | Contacte a soporte si lo ve más de una vez. |

### El bróker y sus órdenes

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `broker_read_failed`, `BROKER_READ_MISSING`, `BROKER_READ_STALE`, `detail_budget`, `detail_unreadable` | El bot no puede leer datos recientes de su bróker. | Espere. Si dura mucho, revise que la app de su bróker funcione. |
| `cancel_not_sent`, `ENTRY_BUDGET_UNAVAILABLE`, `STOP_BUDGET_UNAVAILABLE`, `TRADABILITY_BUDGET_UNAVAILABLE` | El bróker limita cuántas solicitudes puede enviar el bot. El bot reserva lugar primero para los stops. | Nada. |
| `unknown_order`, `cancel_unknown`, `replace_unresolved`, `UNRESOLVED_EXPOSURE` | Aún no se conoce el resultado de una orden. El bot le pregunta al bróker y nunca la envía dos veces. | No repita la orden a mano. Mírela en la app de su bróker. |
| `order_missing`, `order_conflict`, `status_unknown`, `resurrected`, `cancel_failed` | El bróker muestra una orden distinta de lo que espera el bot. | Mire la orden en la app de su bróker. Si sigue igual, contacte a soporte. |
| `foreign_position`, `foreign_order`, `FOREIGN_EXPOSURE` | La cuenta tiene una posición o una orden que el bot no abrió. | Nada si es suya. El bot no la toca. |
| `quantity_mismatch` | El bróker muestra un número de acciones distinto del que explican las órdenes del bot. | Si usted compró más de la misma acción, venda esas acciones usted mismo. Si no, contacte a soporte. |
| `unprotected`, `over_protected`, `closing` | El bot está poniendo, corrigiendo o cambiando un stop, o cerrando una posición. | Espere. Si no termina, llega una alerta. |
| `unprotected_timeout`, `stop_rejected`, `stop_held` | Una posición no tiene un stop confirmado. | Abra ahora la app de su bróker. Ponga un stop o cierre la posición. |
| `exit_refused`, `exit_not_filled`, `extended_exit_slow` | Una venta fue rechazada o no se ejecuta. | Abra la app de su bróker. Revise si la acción está suspendida y ciérrela a mano si hace falta. |
| `held_outside_sessions` | Hay una posición abierta sin ninguna sesión de mercado abierta. | Ahora no se puede vender. El bot la vende cuando abra la próxima sesión. |
| `broker_account`, `account_changing` | Falta la cuenta elegida del bróker, o se está cambiando. | Elija la cuenta en Ajustes y espere a que el bot se reinicie. |

### El trading no está activado

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `trading_enabled`, `authorization_valid` | El trading está permitido. No es un problema. | Nada. |
| `trading_gate_closed`, `GATE_CLOSED`, `trading_disabled` | El trading no está activado para esta cuenta. | Revise que el bróker esté conectado y que la cuenta elegida sea la correcta. |
| `no_broker_key` | No hay ningún bróker conectado. | Conecte su bróker. |
| `credentials_changing`, `restart_pending` | La conexión con el bróker está cambiando. | Espere a que el bot se reinicie. |
| `authorization_file_not_set`, `authorization_file_missing`, `authorization_not_toml`, `authorization_keys_wrong`, `authorization_other_environment`, `authorization_other_key`, `authorization_digest_mismatch` | El trading real no tiene un permiso válido para esta cuenta y estos ajustes. | Active otra vez el trading real. Si no ayuda, contacte a soporte. |
| `generation_variable_missing`, `credential_state_missing`, `credential_state_unreadable`, `credential_state_malformed`, `credential_state_other_environment` | El bot no puede confirmar qué conexión con el bróker está activa. | Contacte a soporte. |

## Por qué no se consideró una acción

| Código | Qué significa | Qué hacer |
| --- | --- | --- |
| `EXCHANGE_NOT_ALLOWED`, `CURRENCY_NOT_ALLOWED`, `SECURITY_TYPE_NOT_ALLOWED`, `SECURITY_TYPE_UNKNOWN`, `SYMBOL_REFUSED` | No es una acción común de una bolsa principal de EE. UU., o el bot no puede saberlo. | Nada. |
| `STRATEGY_LIQUIDITY` | Se negocian muy pocas acciones para comprarla y venderla con seguridad. | Nada. |
| `NO_QUOTE`, `NO_BARS`, `QUOTE_STALE`, `QUOTE_FROM_FUTURE`, `QUOTE_INVALID`, `CONFLICTING_ROWS`, `DELAYED_DATA` | Faltan sus datos de precio, son viejos o se contradicen. | Nada. |

## Qué hacer con cada alerta

**Ahora**: abra de inmediato la app de su bróker. **Hoy**: revíselo antes de la próxima sesión.
**Informativa**: no hay que hacer nada.

| Código | Cuándo | Qué pasó | Qué hacer |
| --- | --- | --- | --- |
| `unprotected-position` | Ahora | Una posición no tiene un stop confirmado. El bot sigue intentando ponerlo. | Si el stop no aparece, ponga uno o cierre la posición en la app de su bróker. |
| `stop-rejected` | Ahora | El bróker rechazó el stop. | Ponga un stop o cierre la posición en la app de su bróker. |
| `exit-refused` | Ahora | El bróker rechazó la venta. | Cierre la posición en la app de su bróker. |
| `exit-not-filled` | Ahora | Una venta no se ejecuta. | Revise en la app de su bróker si la acción está suspendida. No agregue otra orden de venta mientras la primera siga abierta. |
| `flatten-after-close` | Ahora | Había que cerrar una posición, pero el mercado ya estaba cerrado. No se envió ninguna venta. | Decida en la app de su bróker si la conserva o la vende cuando abra el mercado. |
| `not-flat-after-flatten`, `watchdog-not-flat` | Ahora | El día terminó y sigue abierta una posición o una orden. | Ciérrela o cancélela en la app de su bróker. |
| `unknown-order-status` | Ahora | No se conoce el resultado de una orden. El bot no la envía otra vez. | Mire la orden en la app de su bróker. No la repita antes de saberlo. |
| `stream-lost-with-position`, `market-feed-down` | Ahora | Los precios en vivo se detuvieron. Antes de las 9:30 y después de las 16:00 ET el bot no puede vigilar el stop así. | Vigile sus posiciones en la app de su bróker hasta que vuelvan los precios. |
| `bot-crashed`, `bot-down-with-open-trade`, `watchdog-restart-failed` | Ahora | El bot no está funcionando y puede haber una posición abierta. | Revise la posición y su stop en la app de su bróker. Ciérrela a mano si no quiere esperar. |
| `bot-down`, `bot-did-not-start`, `preflight-failed`, `watchdog-restart-refused` | Hoy | El bot no está funcionando, así que no opera. | Abra la app y lea el motivo. Inicie el bot otra vez o contacte a soporte. |
| `bot-did-not-stop` | Hoy | Usted detuvo el bot y sigue funcionando. | Espere un minuto y revise su estado. Contacte a soporte si sigue funcionando. |
| `watchdog-cannot-check` | Hoy | La revisión de seguridad no pudo saber si todo está cerrado. | Mire sus posiciones en la app de su bróker. |
| `broker-reads-failing` | Hoy | El bot no puede leer su cuenta. | Revise que la app de su bróker funcione y que la conexión no se haya quitado allí. |
| `token-needs-confirmation` | Hoy | El bróker le pide confirmar la conexión. | Confírmela en la app de su bróker. |
| `foreign-exposure` | Hoy | La cuenta tiene una posición o una orden que el bot no abrió. | Nada si es suya. Si no, revise quién tiene acceso a su cuenta del bróker. |
| `strategy-not-loaded` | Hoy | El modelo de trading no se cargó. El bot protege las posiciones abiertas y no abre nada nuevo. | Contacte a soporte. |
| `fees-unknown` | Hoy | El bróker aún no informó una comisión, así que el resultado de hoy no es definitivo y las entradas esperan. | Espere. Contacte a soporte si sigue igual al día siguiente. |
| `disk-low`, `api-credentials-unexpected`, `auth-authority` | Hoy | El servidor del bot necesita atención. | Contacte a soporte. |
| `protection-change-ignored` | Hoy | Los ajustes cambiaron con el bot en marcha y el cambio no se aplicó. La protección anterior sigue funcionando. | Abra Ajustes y revise los valores. |
| `risk-command-used` | Hoy | Alguien reanudó las entradas o inició el bot desde uno de sus dispositivos. | Si no fue usted, cierre la sesión de ese dispositivo y cambie su forma de acceso. |
| `device-session` | Hoy | Un dispositivo inició sesión o se cerró su sesión. | Si no fue usted, cierre la sesión de ese dispositivo y cambie su forma de acceso. |
| `remote-auth-blocked` | Hoy | Demasiados intentos fallidos de acceso desde una dirección. Queda bloqueada por un tiempo. | Nada si no fue usted. Si fue usted, espere e inicie sesión otra vez. |
| `daily-ceiling-reached` | Informativa | Se alcanzó el límite de pérdida de hoy. No hay operaciones nuevas hoy. | Nada. Las posiciones abiertas conservan sus stops. |
| `watchdog-restarted-bot` | Informativa | El bot se inició otra vez para cerrar las posiciones del día. | Nada. |
| `observers-stopped` | Informativa | El registro adicional está apagado hoy. El trading continúa. | Nada. |
| `fees-corrected` | Informativa | Se corrigió una comisión con los registros del bróker. El resultado de hoy puede cambiar un poco. | Nada. |
