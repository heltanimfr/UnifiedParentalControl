"""One-time Nintendo login: prints the session token to put in NINTENDO_SESSION_TOKEN.

    docker exec -it pchome-agent python -m pchome_agent.nintendo_login

1. Open the printed link in a browser, sign in with the parent's Nintendo account.
2. On the "Select this account" page, copy the link of the red button (right click,
   copy link address: it starts with npf...://auth#session_token_code=...) and paste it here.
3. Put the printed token in the stack's .env, then restart the stack.
"""
from __future__ import annotations

import asyncio


async def _main() -> None:
    import aiohttp
    from pynintendoparental import Authenticator, NintendoParental

    async with aiohttp.ClientSession() as session:
        auth = Authenticator(client_session=session)
        print("1. Ouvrir ce lien et se connecter avec le compte Nintendo du parent :\n")
        print(auth.login_url, "\n")
        print("2. Sur la page « Sélectionner ce compte », clic droit sur le bouton rouge,")
        print("   copier l'adresse du lien (elle commence par npf), puis la coller ici.\n")
        url = input("Lien : ").strip()
        await auth.async_complete_login(url)
        parental = await NintendoParental.create(auth, lang="fr-FR")
        print("\nConsoles du compte :")
        for dev in parental.devices.values():
            print(f"  {dev.device_id}  {dev.name}")
        print("\n3. Mettre dans le .env de la stack (secret, ne pas le partager) :\n")
        print(f"NINTENDO_SESSION_TOKEN={auth.session_token}")


if __name__ == "__main__":
    asyncio.run(_main())
