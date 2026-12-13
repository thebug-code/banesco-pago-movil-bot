# Política de Privacidad (Privacy Policy)

**Última actualización:** 13 de diciembre de 2026  
**Proyecto:** `banesco-pago-movil-bot`

## 1. Naturaleza del proyecto
`banesco-pago-movil-bot` es una herramienta **personal y autoalojada (self-hosted)** ejecutada exclusivamente por su propio propietario en su dispositivo local. No es un servicio comercial, no ofrece registro público y no procesa datos de terceros.

## 2. Datos a los que accede la aplicación
Para funcionar en el dispositivo del usuario, la aplicación utiliza únicamente la información configurada localmente por el propio titular:

- **API de Gmail (`https://www.googleapis.com/auth/gmail.readonly`):** acceso de **solo lectura** utilizado exclusivamente para localizar el correo de notificación con el código temporal (*Clave de Operaciones Especiales*) enviado por el banco durante una operación iniciada y confirmada previamente por el usuario. La aplicación no modifica, elimina ni envía correos electrónicos, ni lee mensajes ajenos al remitente configurado.
- **Mensajes de Telegram:** recibe instrucciones de texto o notas de voz únicamente del identificador de usuario autorizado (`TELEGRAM_ALLOWED_USER_ID`). Si el usuario utiliza notas de voz o interpretación mediante modelos de lenguaje (Anthropic o Google Gemini), solo se envía la frase de instrucción (por ejemplo, nombre de pila y monto), **nunca** credenciales bancarias, tokens de Gmail, números de cédula ni claves dinámicas.
- **Credenciales locales:** las credenciales y tokens OAuth (`gmail_token.json`, `.env`, `contactos.json`) se almacenan únicamente en el dispositivo del propietario con permisos restringidos (`0600`).

## 3. Uso compartido y almacenamiento de datos de Google
El uso de la información recibida de las APIs de Google cumple con la [Política de datos de usuario de los servicios de API de Google](https://developers.google.com/terms/api-services-user-data-policy), incluidos los requisitos de **Uso Limitado (Limited Use)**:

- Los datos leídos desde Gmail **no se venden, alquilan, transfieren ni comparten** con ningún tercero, ni se envían a modelos de inteligencia artificial externos.
- El código de verificación extraído se utiliza en memoria únicamente para completar la operación en curso y no se almacena en bases de datos externas.

## 4. Revocación del acceso y eliminación de datos
El propietario puede en cualquier momento:
1. Revocar el acceso OAuth desde su cuenta de Google en [https://myaccount.google.com/permissions](https://myaccount.google.com/permissions).
2. Eliminar todos los datos locales borrando los archivos `.env`, `gmail_token.json`, `contactos.json` y el directorio `data/` de su dispositivo.

## 5. Contacto
Para cualquier consulta relacionada con este repositorio, puede contactar al titular a través del repositorio oficial: [https://github.com/thebug-code/banesco-pago-movil-bot](https://github.com/thebug-code/banesco-pago-movil-bot).
