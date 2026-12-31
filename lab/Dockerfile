FROM ghcr.io/wetfoxx/vastgame-desktop@sha256:d3503850e6cac58514a94abdebfa9d814eedc762a87f34411beb25a5ba8909e9
USER root
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends xvfb python3-xlib dbus-x11 x11-utils libgl1-mesa-dri && apt-get clean
RUN echo 'ac8b267458cb88ef02bdbec4c4420e2af51d581496ccb60bb13f59885a4e9376  /opt/vastgame/gem-test/agent.pyz' | sha256sum -c -
COPY test_managed.py cards.py player /fixture/
WORKDIR /fixture
