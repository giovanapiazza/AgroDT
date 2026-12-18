# AgroDT NDVI ↔ ROS 2 / DDS (Jazzy)

Integração **opcional e não destrutiva** para compartilhar o NDVI com o drone, o Husky A300 e outros nós ROS 2. A interface HTML, a API local, a importação manual de imagens e o WebODM permanecem funcionando sem ROS 2.

## Arquitetura

```text
Câmera multiespectral/drone → nó ROS 2 da câmera (RED + NIR, timestamps iguais)
                          ↓  DDS via ROS 2 (RMW)
                  dds_ros2_bridge.py
                          ↓  HTTP localhost:8765, API Key
                    AgroDT app.py → NDVI por captura
                          ↓  banco + npy → leitura pela ponte DDS
                      ROS 2/DDS → drone / Husky / Digital Twin

Fotos originais com EXIF/GPS → WebODM → orthophoto.tif + ndvi_ortomosaico.tif
                                            ↓
                                       ponte DDS → resumo e mapa (se couber)
```

O PX4 usa uXRCE-DDS para expor parte dos tópicos uORB em ROS 2, mas **não publica RED/NIR automaticamente**: as bandas dependem de um driver/nó ROS 2 da câmera (por exemplo no computador de bordo). O Husky A300 pode consumir os resultados através dos mesmos nós ROS 2, se estiver no mesmo domínio DDS e com conectividade e QoS compatíveis.

## Tópicos

| Direção | Tópico | Tipo ROS 2 | QoS |
|---|---|---|---|
| Entrada | `/agrodt/drone/camera/red` | `sensor_msgs/msg/Image` | sensor_data (best_effort, volatile) |
| Entrada | `/agrodt/drone/camera/nir` | `sensor_msgs/msg/Image` | sensor_data (best_effort, volatile) |
| Saída | `/agrodt/ndvi/captures/summary` | `std_msgs/msg/String` (JSON v1) | reliable, transient_local |
| Saída | `/agrodt/ndvi/captures/mean` | `std_msgs/msg/Float32` | reliable, transient_local |
| Saída | `/agrodt/ndvi/captures/map` | `sensor_msgs/msg/Image` (`32FC1`) | sensor_data (best_effort, volatile) |
| Saída | `/agrodt/ndvi/mosaics/summary` | `std_msgs/msg/String` (JSON v1) | reliable, transient_local |
| Saída | `/agrodt/ndvi/mosaics/map` | `sensor_msgs/msg/Image` (`32FC1`) | sensor_data (best_effort, volatile) |

Os resumos incluem `flight_id`, `capture_id` (quando aplicável), `published_stamp` (para correlacionar com `Image.header.stamp`), dimensões e média NDVI. O resumo de ortomosaico inclui CRS e transformação afim quando o GeoTIFF está disponível. **A mensagem Image não carrega um CRS sozinha:** para georreferenciamento use o GeoTIFF original e os dados de projeção. Sem registro de coordenadas não publique comandos de navegação para o Husky.

### Contrato de entrada

- RED e NIR devem ter o **mesmo** `header.stamp.sec` e `header.stamp.nanosec`, na mesma sequência de captura.
- `header.frame_id` descreve o frame óptico, **não** é usado como ID da captura.
- Formatos aceitos: `mono8`, `mono16`, `16UC1`, `32FC1`, imagens de banda única, até 8 milhões de pixels.
- Bandas devem ter **as mesmas dimensões e já estar registradas/alinhadas**: a ponte não faz alinhamento espectral nem calibração radiométrica.
- A ponte faz conversão TIFF **sem alterar o valor dos pixels**, mas metadados EXIF/XMP da fotografia original não são preservados nesse caminho. Para WebODM continue enviando as fotos originais com GPS e calibração.
- Quando uma das bandas não chega em até 30 segundos, o par incompleto é descartado. Só um upload HTTP simultâneo é permitido para evitar sobrecarregar o site.

A análise NDVI do AgroDT continua experimental com dados brutos não calibrados. Não gerar decisões de aplicação agrícola ou missões robóticas autônomas a partir desses resultados sem validação dos dados, georreferenciamento e controles de segurança.

## Instalar e executar (Ubuntu 24.04, ROS 2 Jazzy)

**Terminal 1:** mantenha o AgroDT rodando normalmente em http://127.0.0.1:8765. O WebODM é independente, na porta 8000. Iniciar `python app.py` novamente arquiva a sessão anterior e abre o painel vazio!

**Terminal 2:** inicie a ponte com ROS 2 disponível:

```bash
source /opt/ros/jazzy/setup.bash
cd ~/AgroDT/ndvi

# Ambiente isolado para acessar pacotes ROS instalados pelo apt:
python3 -m venv --system-site-packages .venv-dds
source .venv-dds/bin/activate
pip install -r requirements-webodm.txt

export ROS_DOMAIN_ID=0  # use o MESMO dominio do drone e do Husky
export AGRODT_API_KEY="agrodt-teste-123"  # deve ser identica à usada no app.py
python dds_ros2_bridge.py --flight-id voo_dds_01
```

O comando acima não inicia o WebODM nem o site. Para receber imagens via DDS, o nó de câmera deve publicar bandas RED e NIR com exatamente o mesmo timestamp. Não existe publicação automática de imagens multiespectrais pelo PX4. Caso a ponte falhe em `import rclpy`, confira `source /opt/ros/jazzy/setup.bash` e a utilização do `.venv-dds` com `--system-site-packages`.

**Para somente publicar resultados de testes manuais feitos pelo site**, sem precisar de câmera ROS 2:

```bash
source /opt/ros/jazzy/setup.bash
cd ~/AgroDT/ndvi
source .venv-dds/bin/activate
export ROS_DOMAIN_ID=0
python dds_ros2_bridge.py --publish-only
```

Em outro terminal com ROS 2 ativo:

```bash
source /opt/ros/jazzy/setup.bash
export ROS_DOMAIN_ID=0
ros2 node list
ros2 topic list -t
ros2 topic echo /agrodt/ndvi/captures/summary --once
ros2 topic echo /agrodt/ndvi/mosaics/summary --once
ros2 topic info /agrodt/ndvi/captures/map -v
```

Os comandos `echo --once` aguardam uma publicação se ainda não existir mensagem. Para um teste manual, envie um par RED/NIR pela interface AgroDT; a ponte detectará a captura processada em até alguns segundos e publicará os resultados.

Se você estiver reutilizando a missão Bürgewald, o GeoTIFF gerado pelo WebODM deve aparecer no arquivo local `armazenamento/ortomosaicos/voo_buergewald/ndvi_ortomosaico.tif` (se a sessão não tiver sido arquivada). A ponte transmite o mapa apenas se o array couber em `--max-map-mib` (8 MiB por padrão); caso contrário, publica só metadados, evitando sobrecarregar a rede DDS. Ajuste esse limite com cuidado.

### Considerações de QoS e segurança

- A ponte usa `sensor_data` para as bandas e imagens NDVI e QoS `reliable/transient_local` para resultados resumidos. Ajuste assinantes do drone/Husky de acordo; incompatibilidade de QoS pode deixar tópicos silenciosos.
- O `ROS_DOMAIN_ID`, a implementação RMW e a configuração da rede devem ser compatíveis nos computadores participantes.
- A API HTTP de ingestão é somente `127.0.0.1`. Não exponha a chave API em tópicos ou logs ROS 2.
- ROS 2/DDS não oferece automaticamente autenticação/controle de permissões. Para rede externa, planejar DDS Security, isolamento e ACLs antes de aceitar dados não confiáveis.
- O serviço DDS não precisa ser incorporado ao processo Django/AgroDT: use a ponte separadamente e mantenha processamento e visualização independentes.
- Os tópicos JSON são um primeiro contrato de interoperabilidade. Para produção, recomenda-se criar mensagens ROS 2 específicas em um pacote `agrodt_interfaces`, versionadas, com identidade e georreferenciamento explícitos.

## Testes sem instalar ROS 2

```bash
cd ~/AgroDT/ndvi
source .venv/bin/activate
python -m unittest discover -s tests -p test_dds_bridge.py -v
python -m unittest discover -s tests -v
```

Esses testes cobrem timestamp, comprimento de dados, ordenação de bytes, TIFF, `32FC1` e resultados do banco. **Eles não substituem o teste real de descoberta DDS e transmissão entre dispositivos.**
