"""
Configuração do gunicorn, lida automaticamente pelo comando `gunicorn app:app` do Render.

Worker com threads (gthread): uma requisição demorada, como a primeira carga logo depois
de o servidor reiniciar, não impede o worker de avisar que está vivo. Com o worker sync
padrão, uma requisição presa por mais de 30 s fazia o gunicorn matar o processo
(WORKER TIMEOUT), o que derrubava também as tarefas em segundo plano.
"""

workers = 1          # um processo só: a memória (cache e tarefas) é compartilhada entre as threads
worker_class = "gthread"
threads = 4
timeout = 120        # segundos sem sinal de vida do worker antes de reiniciá-lo
