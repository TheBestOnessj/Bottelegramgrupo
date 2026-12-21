# Política de Privacidad — Remi

**Última actualización:** 21 de diciembre de 2026

Remi ("el bot") es un bot de Telegram para administración y moderación de grupos.
Esta política explica qué datos se tratan, para qué, y cómo puedes ejercer tus derechos.
El uso del bot implica la aceptación de esta política.

## 1. Responsable

- **Responsable:** TheBestOne (desarrollador de Remi)
- **Contacto:** grupo de soporte https://t.me/soportebotremi · @TheBestOne_77 (Telegram)
- **Anuncios:** canal https://t.me/anuncioaremibot

## 2. Datos que tratamos

El bot solo recoge la información estrictamente necesaria para funcionar:

| Categoría | Ejemplos | Finalidad |
|---|---|---|
| Identificadores | ID de chats/grupos, ID de usuarios, @usernames, nombres visibles | Comandos, moderación, menciones |
| Configuración del grupo | Idioma, reglas, mensaje de bienvenida/despedida, filtros, notas, bloqueos, límites de advertencias | Funcionamiento de los módulos |
| Moderación | Advertencias (warns), silencios, baneos, lista negra, baneos de federación, verificaciones (captcha) | Mantener el orden en los grupos |
| Estadísticas de uso | Comandos ejecutados, actividad del grupo, número de miembros | Paneles de estadísticas y mejoras |
| Feedback | Mensajes enviados voluntariamente con `/feedback`, `/sugerir` o `/bug` | Atender reportes y sugerencias |
| Contenido creado por administradores | Reglas, notas, filtros, citas/stickers guardados | Mostrarlos en el grupo correspondiente |
| Funciones sociales y de acceso | Matrimonios y propuestas, karma/reputación, estados AFK (motivo y media opcional), solicitudes de unión y caché de `@usernames` | Ejecutar los comandos sociales y de gestión del grupo |

## 3. Datos que NO tratamos

- **No** pedimos ni guardamos contraseñas, correos ni datos de pago.
- **No** vendemos, alquilamos ni cedemos tus datos a terceros.
- **No** guardamos fotos de perfil: se consultan en el momento de mostrarlas y no se almacenan.
- **No** leemos mensajes privados con otros usuarios; solo se procesan los comandos y mensajes que tú envías al bot o en grupos donde está presente.
- El bot **no está dirigido a menores de 13 años** (en línea con los Términos de Servicio de Telegram).

## 4. Servicios externos

- **Traducción automática:** cuando un chat tiene configurado un idioma, los textos del bot pueden enviarse a servicios de traducción de terceros (Google Translate / MyMemory) para traducirlos. Estos servicios aplican sus propias políticas de privacidad.
- **Almacenamiento:** los datos se guardan en la base de datos (PostgreSQL) del servidor que aloja el bot, o en SQLite local cuando no hay base de datos configurada.
- **Proveedores de IA:** cuando se usan funciones de inteligencia artificial o generación de imágenes, los prompts/mensajes pueden enviarse a servicios externos según las claves configuradas (**Gemini**, **Cerebras**, **OpenRouter**, **Groq** y/o **Pollinations**). Estos servicios aplican sus propias políticas de privacidad.
- **Telegram:** el bot opera a través de la API de Bot de Telegram; aplica la política de privacidad de Telegram.

## 5. Conservación

- Los datos se conservan mientras el grupo siga usando el bot.
- Los administradores pueden borrar los registros del grupo (advertencias, estadísticas, actividad, filtros, notas, verificaciones, feedback, comandos desactivados, bloqueos, lista negra, citas/votos/pack, AFK solicitudes de unión y karma) en cualquier momento con `/limpiar_bd`.
- Si el bot es expulsado de un grupo, los datos del grupo pueden eliminarse a petición del administrador.

## 6. Tus derechos

Puedes en cualquier momento:

- **Solicitar acceso** a los datos que el bot guarda sobre ti.
- **Solicitar la eliminación** de tus datos (advertencias, estadísticas, etc.).
- **Solicitar corrección** de datos incorrectos.

Para ejercerlos, escribe a **@TheBestOne_77** o al grupo de soporte indicando tu ID de usuario de Telegram.

## 7. Seguridad

- El acceso a la base de datos está limitado al servidor que aloja el bot.
- El token del bot y las credenciales de la base de datos se manejan como secretos y nunca se comparten ni se publican.

## 8. Cambios en esta política

Cualquier cambio se publicará en este archivo y se anunciará en el canal de anuncios del bot.
El uso continuado del bot tras un cambio implica su aceptación.

## 9. Contacto

Dudas, solicitudes o reportes: **https://t.me/soportebotremi** · @TheBestOne_77 · `/feedback` dentro del bot.
Anuncios y cambios de esta política: **https://t.me/anuncioaremibot**.
